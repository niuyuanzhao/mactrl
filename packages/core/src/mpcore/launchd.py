"""macOS launchd job specification rendering and reconciler adapter.

Covers per-user LaunchAgents (``gui/<uid>``) and LaunchDaemons (``system``),
inetd-style socket activation, and TCC-anchored services. A service is
*anchored* when ``ProgramArguments[0]`` is a declared anchor executable: the
anchor keeps a stable responsible PID for TCC and replaces only its child on
SIGHUP, so restarts never use ``kickstart -k`` and a definition change never
boots out an anchor that processes outside its tree still depend on.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
import math
import os
from pathlib import Path
import plistlib
import re
import shlex
import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from mpcore.fs import read_plist_dict, write_file_locked
from mpcore.process import (
    ProcessResult,
    ResponsibleFn,
    escaped_dependents,
    process_table,
    responsible_pid,
    run_argv,
)
from mpcore.reconcile import PlanAction, Reconciler, ResourceItem

_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_PID_LINE_RE = re.compile(r"^\s*pid\s*=\s*(\d+)\s*$", re.MULTILINE)
_STATE_LINE_RE = re.compile(r"^\s*state\s*=\s*([^\n]+?)\s*$", re.MULTILINE)
_PROCESS_TYPES = frozenset({"Background", "Standard", "Adaptive", "Interactive"})
# `launchctl bootout` returns before the job leaves the domain; bootstrapping the
# same label in that window fails with EIO (exit 5).
_UNLOAD_POLL_SECONDS = 0.25
_DEFAULT_UNLOAD_TIMEOUT_SECONDS = 10.0
_BOOTSTRAP_MAX_ATTEMPTS = 8
_BOOTSTRAP_RETRY_SECONDS = 0.5
_BOOTSTRAP_TRANSIENT_STATUS = 5
_ANCHOR_ONCE_FLAG = "--once"
_ANCHOR_SEPARATOR = "--"
DEFAULT_DAEMON_DIR = "/Library/LaunchDaemons"

RunnerFn = Callable[[Sequence[str]], ProcessResult]
DependentsProbe = Callable[[str, int], int]
ProcessType = Literal["Background", "Standard", "Adaptive", "Interactive"]
Domain = Literal["gui", "system"]
RestartMethod = Literal["sighup", "kickstart", "kickstart-kill"]
_UNSET_PROBE: Any = object()


def default_dependents_probe(
    runner: RunnerFn = run_argv,
    responsible: ResponsibleFn | None = None,
) -> DependentsProbe:
    """Build a ``DependentsProbe`` counting escaped TCC dependents from a fresh ``ps`` table.

    Fails closed (returns 1) if ``ps`` fails so a broken process probe never unloads a live anchor.
    """

    def probe(_label: str, anchor_pid: int) -> int:
        try:
            table = process_table(runner)
        except RuntimeError:
            return 1
        resp_fn = responsible if responsible is not None else responsible_pid
        return len(escaped_dependents(anchor_pid, table, resp_fn))

    return probe


def _validate_label(label: str) -> str:
    if not isinstance(label, str) or not _LABEL_RE.fullmatch(label):
        raise ValueError(f"invalid launchd label: {label!r}")
    if ".." in label:
        raise ValueError(f"invalid launchd label: {label!r}")
    return label


def _check_text(value: str, field: str) -> str:
    if not value or "\x00" in value:
        raise ValueError(f"{field} must be a non-empty string without NUL")
    return value


class SocketListener(BaseModel):
    """One launchd ``Sockets`` listener dictionary (inet service or Unix path)."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    sock_service_name: str | None = None
    sock_node_name: str | None = None
    sock_type: Literal["stream", "dgram", "seqpacket"] | None = None
    sock_family: Literal["IPv4", "IPv6", "IPv4v6", "Unix"] | None = None
    sock_passive: bool | None = None
    sock_path_name: str | None = None
    sock_path_mode: int | None = None

    @model_validator(mode="after")
    def _one_address(self) -> SocketListener:
        if (self.sock_service_name is None) == (self.sock_path_name is None):
            raise ValueError("a socket listener needs exactly one of sock_service_name or sock_path_name")
        for name in ("sock_service_name", "sock_node_name", "sock_path_name"):
            value = getattr(self, name)
            if value is not None:
                _check_text(value, name)
        if self.sock_path_mode is not None and not 0 <= self.sock_path_mode <= 0o777:
            raise ValueError("sock_path_mode must be a permission mode between 0 and 0o777")
        return self


class InetdCompatibility(BaseModel):
    """launchd ``inetdCompatibility``: one process per connection when ``wait`` is False."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    wait: bool
    instances: int | None = Field(default=None, ge=1)


_SOCKET_KEYS = {
    "sock_service_name": "SockServiceName",
    "sock_node_name": "SockNodeName",
    "sock_type": "SockType",
    "sock_family": "SockFamily",
    "sock_passive": "SockPassive",
    "sock_path_name": "SockPathName",
    "sock_path_mode": "SockPathMode",
}
_SOCKET_FIELDS = {plist_key: field for field, plist_key in _SOCKET_KEYS.items()}


class ServiceSpec(BaseModel):
    """Typed declaration for a launchd LaunchAgent or LaunchDaemon property list."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    label: str
    program_arguments: list[str]
    program: str | None = None
    domain: Domain = "gui"
    working_directory: str | None = None
    environment_variables: dict[str, str] = Field(default_factory=dict)
    run_at_load: bool = True
    keep_alive: bool | dict[str, Any] = False
    start_interval: int | None = None
    throttle_interval: int | None = None
    watch_paths: list[str] = Field(default_factory=list)
    sockets: dict[str, SocketListener | list[SocketListener]] = Field(default_factory=dict)
    inetd_compatibility: InetdCompatibility | None = None
    process_type: ProcessType | None = None
    posix_spawn_type: ProcessType | None = None
    materialize_dataless_files: bool | None = None
    stdout_path: str | None = None
    stderr_path: str | None = None
    plist_dir: str | None = None

    @field_validator("label")
    @classmethod
    def _check_label(cls, value: str) -> str:
        return _validate_label(value)

    @field_validator("program_arguments")
    @classmethod
    def _check_program_arguments(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("program_arguments must not be empty")
        for arg in value:
            if not arg or "\x00" in arg:
                raise ValueError("program_arguments entries must be non-empty strings without NUL")
        return value

    @field_validator("program")
    @classmethod
    def _check_program(cls, value: str | None) -> str | None:
        if value is not None and (not value.startswith("/") or "\x00" in value):
            raise ValueError("program must be an absolute path without NUL")
        return value

    @field_validator("start_interval", "throttle_interval")
    @classmethod
    def _check_interval(cls, value: int | None) -> int | None:
        if value is not None and value <= 0:
            raise ValueError("intervals must be positive")
        return value

    @field_validator("watch_paths")
    @classmethod
    def _check_watch_paths(cls, value: list[str]) -> list[str]:
        seen: set[str] = set()
        for entry in value:
            if not entry or "\x00" in entry:
                raise ValueError("watch_paths entries must be non-empty strings without NUL")
            if entry in seen:
                raise ValueError("watch_paths entries must not contain duplicates")
            seen.add(entry)
        return value

    @field_validator("sockets")
    @classmethod
    def _check_sockets(cls, value: dict[str, Any]) -> dict[str, Any]:
        for name, listeners in value.items():
            _check_text(name, "socket name")
            if isinstance(listeners, list) and not listeners:
                raise ValueError("a socket entry must declare at least one listener")
        return value

    @model_validator(mode="after")
    def _check_inetd(self) -> ServiceSpec:
        if self.inetd_compatibility is not None and not self.sockets:
            raise ValueError("inetd_compatibility requires sockets")
        return self


def _is_manual_oneshot(spec: ServiceSpec) -> bool:
    """Manual one-shot jobs (loaded without starting on load, no KeepAlive, no triggers)."""
    return spec.run_at_load is False and spec.keep_alive is False and not _is_on_demand(spec)


def _is_on_demand(spec: ServiceSpec) -> bool:
    """Jobs that legitimately sit loaded without a PID until a trigger fires."""
    return spec.keep_alive is False and (
        spec.start_interval is not None or bool(spec.watch_paths) or bool(spec.sockets)
    )


def anchor_options(spec: ServiceSpec) -> list[str] | None:
    """Return the anchor option words before ``--``; None when the spec has no separator."""
    args = spec.program_arguments
    if _ANCHOR_SEPARATOR not in args[1:]:
        return None
    return args[1:args.index(_ANCHOR_SEPARATOR, 1)]


def _is_anchored_argv(argv: Sequence[str], anchor_executables: Collection[str]) -> bool:
    """True when `argv` invokes a declared TCC anchor executable in long-lived mode (not `--once`)."""
    if not argv or argv[0] not in anchor_executables:
        return False
    if _ANCHOR_SEPARATOR not in argv[1:]:
        return True
    options = list(argv[1:argv.index(_ANCHOR_SEPARATOR, 1)])
    return _ANCHOR_ONCE_FLAG not in options


def is_anchored(spec: ServiceSpec, anchor_executables: Collection[str]) -> bool:
    """True for a long-lived service supervised by a declared TCC anchor executable."""
    return spec.program is None and _is_anchored_argv(spec.program_arguments, anchor_executables)


def _socket_to_plist(listener: SocketListener) -> dict[str, Any]:
    return {
        _SOCKET_KEYS[name]: value
        for name, value in listener.model_dump().items()
        if value is not None
    }


def _merged_environment(spec: ServiceSpec, default_env: Mapping[str, str] | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    if default_env and spec.domain == "gui":
        for key, value in default_env.items():
            if value:
                merged[str(key)] = str(value)
    merged.update(spec.environment_variables)
    return merged


def _spec_to_plist_dict(spec: ServiceSpec, *, default_env: Mapping[str, str] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "Label": spec.label,
        "ProgramArguments": list(spec.program_arguments),
        "RunAtLoad": spec.run_at_load,
        "KeepAlive": spec.keep_alive,
    }
    optional: dict[str, Any] = {
        "Program": spec.program,
        "WorkingDirectory": spec.working_directory,
        "StartInterval": spec.start_interval,
        "ThrottleInterval": spec.throttle_interval,
        "ProcessType": spec.process_type,
        "POSIXSpawnType": spec.posix_spawn_type,
        "MaterializeDatalessFiles": spec.materialize_dataless_files,
        "StandardOutPath": spec.stdout_path,
        "StandardErrorPath": spec.stderr_path,
    }
    payload.update({key: value for key, value in optional.items() if value is not None})
    merged_env = _merged_environment(spec, default_env)
    if merged_env:
        payload["EnvironmentVariables"] = dict(sorted(merged_env.items()))
    if spec.watch_paths:
        payload["WatchPaths"] = list(spec.watch_paths)
    if spec.sockets:
        payload["Sockets"] = {
            name: [_socket_to_plist(item) for item in listeners]
            if isinstance(listeners, list) else _socket_to_plist(listeners)
            for name, listeners in spec.sockets.items()
        }
    if spec.inetd_compatibility is not None:
        inetd: dict[str, Any] = {"Wait": spec.inetd_compatibility.wait}
        if spec.inetd_compatibility.instances is not None:
            inetd["Instances"] = spec.inetd_compatibility.instances
        payload["inetdCompatibility"] = inetd
    return payload


def _str_or_none(data: dict[str, Any], key: str) -> str | None:
    value = data.get(key)
    return value if isinstance(value, str) else None


def _int_or_none(data: dict[str, Any], key: str) -> int | None:
    value = data.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _bool_or_none(data: dict[str, Any], key: str) -> bool | None:
    value = data.get(key)
    return value if isinstance(value, bool) else None


def _known_process_type(data: dict[str, Any], key: str) -> str | None:
    value = data.get(key)
    return value if isinstance(value, str) and value in _PROCESS_TYPES else None


def _socket_from_plist(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("socket listener must be a dictionary")
    return {_SOCKET_FIELDS[key]: value for key, value in raw.items() if key in _SOCKET_FIELDS}


def _sockets_from_plist(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    return {
        name: [_socket_from_plist(item) for item in value] if isinstance(value, list) else _socket_from_plist(value)
        for name, value in raw.items()
    }


def _plist_dict_to_spec(data: dict[str, Any], plist_dir: Path, domain: Domain = "gui") -> ServiceSpec | None:
    label = data.get("Label")
    args = data.get("ProgramArguments")
    if not isinstance(label, str) or not isinstance(args, list):
        return None
    if not all(isinstance(item, str) for item in args):
        return None
    env = data.get("EnvironmentVariables")
    env_clean = {str(k): str(v) for k, v in env.items()} if isinstance(env, dict) else {}
    raw_watch_paths = data.get("WatchPaths")
    watch_paths_clean: list[str] = []
    if isinstance(raw_watch_paths, list):
        if not all(isinstance(item, str) for item in raw_watch_paths):
            return None
        watch_paths_clean = list(raw_watch_paths)
    raw_inetd = data.get("inetdCompatibility")
    inetd = None
    if isinstance(raw_inetd, dict):
        inetd = {"wait": raw_inetd.get("Wait"), "instances": _int_or_none(raw_inetd, "Instances")}
    try:
        return ServiceSpec(
            label=label,
            program_arguments=list(args),
            program=_str_or_none(data, "Program"),
            domain=domain,
            working_directory=_str_or_none(data, "WorkingDirectory"),
            environment_variables=env_clean,
            run_at_load=bool(data.get("RunAtLoad", False)),
            keep_alive=data.get("KeepAlive", False),
            start_interval=_int_or_none(data, "StartInterval"),
            throttle_interval=_int_or_none(data, "ThrottleInterval"),
            watch_paths=watch_paths_clean,
            sockets=_sockets_from_plist(data.get("Sockets")),
            inetd_compatibility=inetd,
            process_type=_known_process_type(data, "ProcessType"),
            posix_spawn_type=_known_process_type(data, "POSIXSpawnType"),
            materialize_dataless_files=_bool_or_none(data, "MaterializeDatalessFiles"),
            stdout_path=_str_or_none(data, "StandardOutPath"),
            stderr_path=_str_or_none(data, "StandardErrorPath"),
            plist_dir=str(plist_dir),
        )
    except ValueError:
        return None


def render_plist_bytes(spec: ServiceSpec, *, default_env: Mapping[str, str] | None = None) -> bytes:
    """Serialize a ServiceSpec to XML property list bytes using stdlib plistlib.

    When ``default_env`` is supplied and ``spec.domain == "gui"``, missing keys are populated in
    ``EnvironmentVariables`` without overwriting values declared by ``spec``. System-domain
    daemons never receive user-domain defaults.
    """
    return plistlib.dumps(_spec_to_plist_dict(spec, default_env=default_env), fmt=plistlib.FMT_XML, sort_keys=True)


def plist_matches_spec(path: Path, spec: ServiceSpec, *, default_env: Mapping[str, str] | None = None) -> bool:
    """Compare parsed plist dicts so formatting or key-order differences do not trigger reloads."""
    if not path.is_file():
        return False
    existing = read_plist_dict(path)
    return existing is not None and existing == plistlib.loads(render_plist_bytes(spec, default_env=default_env))


def _parse_launchctl_print(stdout: bytes) -> int | None:
    text = stdout.decode("utf-8", errors="replace")
    state_match = _STATE_LINE_RE.search(text)
    if state_match is None or state_match.group(1).strip().lower() != "running":
        return None
    pid_match = _PID_LINE_RE.search(text)
    if pid_match is None:
        return None
    pid = int(pid_match.group(1))
    if pid <= 0:
        return None
    return pid


def _parse_print_arguments(stdout: bytes) -> list[str] | None:
    """Return the loaded ProgramArguments from `launchctl print`, or None when absent."""
    lines = stdout.decode("utf-8", errors="replace").splitlines()
    for index, line in enumerate(lines):
        if line.strip() == "arguments = {":
            values: list[str] = []
            for item in lines[index + 1:]:
                if item.strip() == "}":
                    return values
                values.append(item.strip())
            return None
    return None


def _is_not_found(result: ProcessResult) -> bool:
    if result.timed_out or result.returncode == 0:
        return False
    err = result.stderr.decode("utf-8", errors="replace").casefold()
    if "could not find domain" in err or "domain not found" in err:
        return False
    return result.returncode == 3 or "could not find service" in err or "service not found" in err


def _is_bootout_not_loaded(result: ProcessResult) -> bool:
    if result.timed_out:
        return False
    err = result.stderr.decode("utf-8", errors="replace").casefold()
    return _is_not_found(result) or "no such process" in err or "not loaded" in err


def _is_transient_bootstrap_failure(result: ProcessResult) -> bool:
    if result.timed_out or result.returncode == 0:
        return False
    err = result.stderr.decode("utf-8", errors="replace").casefold()
    return result.returncode == _BOOTSTRAP_TRANSIENT_STATUS or "input/output error" in err


def _failure_detail(result: ProcessResult) -> str:
    if result.timed_out:
        return "timed out"
    err = result.stderr.decode("utf-8", errors="replace").strip()
    return err or f"exit {result.returncode}"


def _validate_plist_bytes(raw: bytes) -> None:
    loaded = plistlib.loads(raw)
    if not isinstance(loaded, dict) or not loaded.get("Label"):
        raise ValueError("rendered plist is missing Label")


@dataclass(frozen=True)
class DeferredReload:
    """A changed definition written to disk but not loaded, to protect anchor dependents."""

    label: str
    anchor_pid: int
    dependents: int | None


@dataclass(frozen=True)
class PrivilegedStep:
    """One root command for the operator runbook; never executed by the platform."""

    argv: tuple[str, ...]
    purpose: str
    allow_failure: bool = False
    repeat_until_failure: bool = False


class LaunchdAdapter:
    """ResourceAdapter managing job plists and launchctl state in one launchd domain."""

    name = "launchd"

    def __init__(
        self,
        plist_dir: Path | str,
        *,
        runner: RunnerFn | None = None,
        uid: int | None = None,
        domain: Domain = "gui",
        managed_labels: Iterable[str] | None = None,
        anchor_executables: Iterable[str] = (),
        dependents_probe: DependentsProbe | None = _UNSET_PROBE,
        force_reload: Iterable[str] = (),
        launchctl_bin: str = "/bin/launchctl",
        unload_timeout: float = _DEFAULT_UNLOAD_TIMEOUT_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if isinstance(unload_timeout, bool) or not math.isfinite(unload_timeout) or unload_timeout <= 0:
            raise ValueError("unload_timeout must be a positive finite number of seconds")
        if domain not in ("gui", "system"):
            raise ValueError("domain must be 'gui' or 'system'")
        self._plist_dir = Path(plist_dir)
        self._runner: RunnerFn = runner if runner is not None else run_argv
        self._uid = os.getuid() if uid is None else int(uid)
        self._domain_kind: Domain = domain
        self._managed_labels = (
            frozenset(_validate_label(label) for label in managed_labels)
            if managed_labels is not None
            else None
        )
        self._anchors = frozenset(anchor_executables)
        if dependents_probe is _UNSET_PROBE:
            self._dependents_probe: DependentsProbe | None = (
                default_dependents_probe(self._runner) if self._anchors else None
            )
        else:
            self._dependents_probe = dependents_probe
        self._force_reload = frozenset(_validate_label(label) for label in force_reload)
        self._launchctl_bin = launchctl_bin
        self._unload_timeout = float(unload_timeout)
        self._sleep = sleep
        self._clock = clock
        self._pruned_labels: set[str] = set()
        self._deferred: dict[str, DeferredReload] = {}

    @property
    def domain(self) -> str:
        return "system" if self._domain_kind == "system" else f"gui/{self._uid}"

    @property
    def deferred(self) -> Mapping[str, DeferredReload]:
        """Definitions written to disk but intentionally not loaded in this run."""
        return dict(self._deferred)

    def defer_label(self, label: str, reason: DeferredReload) -> DeferredReload:
        """Record a deferral on ``label`` (for example, because a retired legacy job is still deferred)."""
        clean = _validate_label(label)
        entry = DeferredReload(label=clean, anchor_pid=reason.anchor_pid, dependents=reason.dependents)
        self._deferred[clean] = entry
        return entry

    def _service_target(self, label: str) -> str:
        return f"{self.domain}/{_validate_label(label)}"

    def _plist_path(self, label: str) -> Path:
        return self._plist_dir / f"{_validate_label(label)}.plist"

    def _is_owned(self, label: str) -> bool:
        return self._managed_labels is None or label in self._managed_labels

    def _normalize(self, spec: ServiceSpec) -> ServiceSpec:
        if spec.domain != self._domain_kind:
            raise ValueError(
                f"spec {spec.label!r} targets the {spec.domain} domain; adapter manages {self._domain_kind}"
            )
        return spec.model_copy(update={"plist_dir": str(self._plist_dir)})

    def _coerce_spec(self, value: Any) -> ServiceSpec:
        if isinstance(value, ServiceSpec):
            return self._normalize(value)
        if isinstance(value, dict):
            return self._normalize(ServiceSpec.model_validate(value))
        raise TypeError(f"expected ServiceSpec or dict, got {type(value).__name__}")

    def _query_service_state(self, label: str) -> bytes | None:
        target = self._service_target(label)
        result = self._runner([self._launchctl_bin, "print", target])
        if not result.timed_out and result.returncode == 0:
            return result.stdout
        if _is_not_found(result):
            return None
        raise RuntimeError(f"launchctl print failed for {target}: {_failure_detail(result)}")

    def running_pid(self, label: str) -> int | None:
        """PID launchd reports for a running job (the anchor PID for anchored services)."""
        state = self._query_service_state(label)
        return None if state is None else _parse_launchctl_print(state)

    def is_loaded(self, label: str) -> bool:
        """True when the label is present in the adapter's launchd domain."""
        return self._query_service_state(label) is not None

    def _read_spec_from_disk(self, path: Path) -> ServiceSpec | None:
        parsed = read_plist_dict(path)
        if parsed is None:
            return None
        return _plist_dict_to_spec(parsed, self._plist_dir, self._domain_kind)

    def _state_matches(self, state: bytes, spec: ServiceSpec) -> bool:
        loaded_args = _parse_print_arguments(state)
        if loaded_args is not None and loaded_args != spec.program_arguments:
            return False
        return _is_on_demand(spec) or _is_manual_oneshot(spec) or _parse_launchctl_print(state) is not None

    def _is_active(self, label: str, spec: ServiceSpec) -> bool:
        state = self._query_service_state(label)
        return state is not None and self._state_matches(state, spec)

    def _bootout(self, label: str) -> None:
        bootout = self._runner([self._launchctl_bin, "bootout", self._service_target(label)])
        if bootout.timed_out or (bootout.returncode != 0 and not _is_bootout_not_loaded(bootout)):
            raise RuntimeError(f"launchctl bootout failed for {label}: {_failure_detail(bootout)}")

    def _wait_until_unloaded(self, label: str) -> None:
        deadline = self._clock() + self._unload_timeout
        while self._query_service_state(label) is not None:
            if self._clock() >= deadline:
                raise RuntimeError(
                    f"launchd service {self._service_target(label)} is still loaded "
                    f"{self._unload_timeout:g}s after bootout"
                )
            self._sleep(_UNLOAD_POLL_SECONDS)

    def _bootstrap(self, label: str, plist_path: Path) -> None:
        argv = [self._launchctl_bin, "bootstrap", self.domain, str(plist_path)]
        for attempt in range(1, _BOOTSTRAP_MAX_ATTEMPTS + 1):
            boot = self._runner(argv)
            if not boot.timed_out and boot.returncode == 0:
                return
            if not _is_transient_bootstrap_failure(boot):
                raise RuntimeError(f"launchctl bootstrap failed for {label}: {_failure_detail(boot)}")
            if attempt < _BOOTSTRAP_MAX_ATTEMPTS:
                self._sleep(_BOOTSTRAP_RETRY_SECONDS)
        raise RuntimeError(
            f"launchctl bootstrap failed for {label} after {_BOOTSTRAP_MAX_ATTEMPTS} attempts: "
            f"{_failure_detail(boot)}"
        )

    def _launchctl(self, *args: str) -> None:
        result = self._runner([self._launchctl_bin, *args])
        if result.timed_out or result.returncode != 0:
            raise RuntimeError(f"launchctl {' '.join(args)} failed: {_failure_detail(result)}")

    def _require_mutation_privilege(self) -> None:
        if self._domain_kind == "system" and os.geteuid() != 0:
            raise PermissionError(
                "system-domain jobs are installed through privileged_install_steps(); "
                "the platform never runs them without root"
            )

    def inspect(self) -> list[ResourceItem]:
        items: list[ResourceItem] = []
        for path in sorted(self._plist_dir.glob("*.plist")):
            if path.is_symlink() or not path.is_file():
                continue
            label = path.stem
            try:
                _validate_label(label)
            except ValueError:
                continue
            spec = self._read_spec_from_disk(path)
            if spec is not None and spec.label != label:
                spec = None
            owned = self._is_owned(label)
            if not owned:
                items.append(ResourceItem(id=label, desired_state=spec, managed=False))
                continue
            if spec is not None:
                active = self._is_active(label, spec)
                effective_state = spec if active else None
            else:
                self._query_service_state(label)
                effective_state = None
            items.append(ResourceItem(id=label, desired_state=effective_state, managed=True))
        # A missing plist must not turn a failed launchd probe into an add,
        # and a label still loaded in launchd without a plist must surface as drifted state.
        if self._managed_labels is not None:
            for label in sorted(self._managed_labels - {item.id for item in items}):
                if self._query_service_state(label) is not None:
                    items.append(ResourceItem(id=label, desired_state=None, managed=True))
        return items

    def _anchor_reload_blocked(self, label: str, spec: ServiceSpec, state: bytes | None) -> DeferredReload | None:
        """Return a deferral when replacing a live anchor would strand outside dependents."""
        if state is None or not is_anchored(spec, self._anchors) or label in self._force_reload:
            return None
        anchor_pid = _parse_launchctl_print(state)
        if anchor_pid is None:
            return None
        count = self._dependents_probe(label, anchor_pid) if self._dependents_probe is not None else None
        if count == 0:
            return None
        return DeferredReload(label=label, anchor_pid=anchor_pid, dependents=count)

    def apply_action(self, action: PlanAction) -> None:
        label = _validate_label(action.id)
        if not self._is_owned(label):
            raise PermissionError(f"launchd label {label!r} is outside managed_labels")
        self._require_mutation_privilege()
        plist_path = self._plist_path(label)
        target = self._service_target(label)

        if action.op == "remove":
            self._bootout(label)
            if plist_path.exists():
                plist_path.unlink()
            self._pruned_labels.add(label)
            self._wait_until_unloaded(label)
            return

        if action.op not in ("add", "update"):
            return

        spec = self._coerce_spec(action.payload)
        if spec.label != label:
            raise ValueError(f"action id {label!r} does not match spec.label {spec.label!r}")
        if action.payload is not None and isinstance(action.payload, ServiceSpec) and action.payload.plist_dir:
            if Path(action.payload.plist_dir).resolve() != self._plist_dir.resolve():
                raise ValueError("spec.plist_dir does not match LaunchdAdapter plist_dir")

        anchored = is_anchored(spec, self._anchors)
        state = self._query_service_state(label) if action.op == "update" and anchored else None
        blocked = self._anchor_reload_blocked(label, spec, state)
        plist_bytes = render_plist_bytes(spec)
        write_file_locked(plist_path, plist_bytes, mode="atomic", file_mode=0o644, validate=_validate_plist_bytes)
        if blocked is not None:
            self._deferred[label] = blocked
            return
        self._deferred.pop(label, None)

        if action.op == "update":
            self._bootout(label)
            self._wait_until_unloaded(label)

        self._bootstrap(label, plist_path)

        if not _is_manual_oneshot(spec) and not self._is_active(label, spec):
            kick = self._runner([self._launchctl_bin, "kickstart", *([] if anchored else ["-k"]), target])
            if kick.timed_out or kick.returncode != 0:
                err = kick.stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"launchctl kickstart failed for {label}: {err or kick.returncode}")

        self._pruned_labels.discard(label)

    def restart(self, label: str) -> RestartMethod:
        """Restart a loaded job: SIGHUP for a running anchor (child only), else kickstart."""
        label = _validate_label(label)
        if not self._is_owned(label):
            raise PermissionError(f"launchd label {label!r} is outside managed_labels")
        self._require_mutation_privilege()
        spec = self._read_spec_from_disk(self._plist_path(label))
        if spec is None:
            raise FileNotFoundError(f"no readable plist for {label!r} in {self._plist_dir}")
        target = self._service_target(label)
        if is_anchored(spec, self._anchors):
            if self.running_pid(label) is not None:
                self._launchctl("kill", "SIGHUP", target)
                return "sighup"
            self._launchctl("kickstart", target)
            return "kickstart"
        self._launchctl("kickstart", "-k", target)
        return "kickstart-kill"

    def run_transient(
        self,
        spec: ServiceSpec,
        *,
        until: Callable[[], bool],
        timeout: float,
        poll: float = _UNLOAD_POLL_SECONDS,
    ) -> bool:
        """Load a one-shot job, wait until `until()` holds or the deadline passes, then unload it."""
        spec = self._normalize(spec)
        self._require_mutation_privilege()
        label = spec.label
        plist_path = self._plist_path(label)
        self._bootout(label)
        self._wait_until_unloaded(label)
        self._plist_dir.mkdir(parents=True, exist_ok=True)
        write_file_locked(plist_path, render_plist_bytes(spec), mode="atomic", file_mode=0o644,
                          validate=_validate_plist_bytes)
        try:
            self._bootstrap(label, plist_path)
            deadline = self._clock() + timeout
            while not until():
                if self._clock() >= deadline:
                    return False
                self._sleep(poll)
            return True
        finally:
            self._bootout(label)
            plist_path.unlink(missing_ok=True)

    def _retire_anchor_blocked(self, label: str, plist_path: Path, state: bytes | None) -> DeferredReload | None:
        """Return a deferral when retiring a loaded anchored label would strand outside dependents."""
        if state is None or not self._anchors or label in self._force_reload:
            return None
        on_disk = (
            self._read_spec_from_disk(plist_path)
            if (plist_path.is_file() and not plist_path.is_symlink())
            else None
        )
        loaded_args = _parse_print_arguments(state)
        anchored = (on_disk is not None and is_anchored(on_disk, self._anchors)) or (
            loaded_args is not None and _is_anchored_argv(loaded_args, self._anchors)
        )
        if not anchored:
            return None
        anchor_pid = _parse_launchctl_print(state)
        if anchor_pid is None:
            return None
        count = self._dependents_probe(label, anchor_pid) if self._dependents_probe is not None else None
        if count == 0:
            return None
        return DeferredReload(label=label, anchor_pid=anchor_pid, dependents=count)

    def retire_label(self, label: str, *, dry_run: bool = False) -> bool:
        """Unload and delete a retired legacy label outside managed_labels; return True if present and safe."""
        clean = _validate_label(label)
        plist_path = self._plist_path(clean)
        plist_present = plist_path.is_symlink() or plist_path.exists()
        state = self._query_service_state(clean)
        loaded = state is not None
        if not plist_present and not loaded:
            return False
        blocked = self._retire_anchor_blocked(clean, plist_path, state)
        if blocked is not None:
            self._deferred[clean] = blocked
            return False
        self._deferred.pop(clean, None)
        if dry_run:
            return True
        self._require_mutation_privilege()
        if loaded:
            self._bootout(clean)
        if plist_present:
            plist_path.unlink(missing_ok=True)
        if loaded:
            self._wait_until_unloaded(clean)
        return True

    def verify(self, desired: Sequence[ResourceItem]) -> bool:
        desired_labels: set[str] = set()
        for item in desired:
            if not item.managed:
                continue
            label = _validate_label(item.id)
            if not self._is_owned(label) or label in self._deferred:
                return False
            desired_labels.add(label)
            want = self._coerce_spec(item.desired_state)
            if want.label != label:
                return False
            on_disk = self._read_spec_from_disk(self._plist_path(label))
            if on_disk is None or render_plist_bytes(on_disk) != render_plist_bytes(want):
                return False
            if not self._is_active(label, want):
                return False

        # Verify pruned managed labels are absent on disk and no longer loaded/running.
        for label in sorted(self._pruned_labels - desired_labels):
            if self._plist_path(label).exists():
                return False
            if self._query_service_state(label) is not None:
                return False

        # Also check any other explicitly managed labels absent from desired if no plist remains.
        if self._managed_labels is not None:
            for label in sorted(self._managed_labels - desired_labels - self._pruned_labels):
                if not self._plist_path(label).exists() and self._query_service_state(label) is not None:
                    return False

        return True


def stage_system_plist(spec: ServiceSpec, staging_dir: Path | str) -> Path:
    """Write a system-domain job plist to a user-owned staging directory for privileged install."""
    if spec.domain != "system":
        raise ValueError("only system-domain specs are staged for privileged install")
    staged = Path(staging_dir) / f"{spec.label}.plist"
    staged.parent.mkdir(parents=True, exist_ok=True)
    write_file_locked(staged, render_plist_bytes(spec), mode="atomic", file_mode=0o644,
                      validate=_validate_plist_bytes)
    return staged


def privileged_install_steps(
    spec: ServiceSpec,
    staged_plist: Path | str,
    *,
    daemon_dir: str = DEFAULT_DAEMON_DIR,
) -> list[PrivilegedStep]:
    """Ordered root commands that install and (re)load a staged LaunchDaemon plist."""
    if spec.domain != "system":
        raise ValueError("privileged install applies to system-domain specs only")
    dest = f"{daemon_dir}/{spec.label}.plist"
    target = f"system/{spec.label}"
    return [
        PrivilegedStep(("/usr/bin/sudo", "/usr/bin/install", "-o", "root", "-g", "wheel", "-m", "644",
                        str(staged_plist), dest), f"install {dest} as root:wheel 0644"),
        PrivilegedStep(("/usr/bin/sudo", "/bin/launchctl", "bootout", target),
                       "unload the previous definition; not loaded is expected on first install",
                       allow_failure=True),
        PrivilegedStep(("/usr/bin/sudo", "/bin/launchctl", "print", target),
                       "wait until the label has left the system domain", repeat_until_failure=True),
        PrivilegedStep(("/usr/bin/sudo", "/bin/launchctl", "bootstrap", "system", dest),
                       "load the new definition; retry on 'Input/output error' while launchd finishes the unload"),
    ]


def privileged_uninstall_steps(spec: ServiceSpec, *, daemon_dir: str = DEFAULT_DAEMON_DIR) -> list[PrivilegedStep]:
    """Ordered root commands that unload and delete a LaunchDaemon."""
    if spec.domain != "system":
        raise ValueError("privileged uninstall applies to system-domain specs only")
    dest = f"{daemon_dir}/{spec.label}.plist"
    return [
        PrivilegedStep(("/usr/bin/sudo", "/bin/launchctl", "bootout", f"system/{spec.label}"),
                       "unload the daemon; not loaded is fine", allow_failure=True),
        PrivilegedStep(("/usr/bin/sudo", "/bin/rm", "-f", dest), f"delete {dest}"),
    ]


def service_plist_dir(profile: Any, spec: ServiceSpec | Any, plist_dir: Path | str | None = None) -> Path:
    """Resolve the launchd plist directory for a profile and ServiceSpec."""
    if plist_dir is not None:
        return Path(plist_dir).expanduser().resolve()
    raw = getattr(spec, "plist_dir", None)
    if raw:
        return Path(raw).expanduser().resolve()
    if getattr(spec, "domain", "gui") == "system":
        return Path(DEFAULT_DAEMON_DIR).resolve()
    state = getattr(profile, "state_dir", None)
    if state:
        return (Path(state).expanduser() / "launchd").resolve()
    return (Path.home() / "Library" / "LaunchAgents").resolve()


def adapter_for_service(
    profile: Any,
    spec_or_label: ServiceSpec | str,
    *,
    runner: RunnerFn | None = None,
    dependents_probe: DependentsProbe | None = _UNSET_PROBE,
    plist_dir: Path | str | None = None,
    single: bool = False,
) -> tuple[LaunchdAdapter, list[ResourceItem]]:
    """Build an adapter for one declared service or its full domain/path group."""
    label = spec_or_label.label if isinstance(spec_or_label, ServiceSpec) else str(spec_or_label)
    enabled = {None, *(getattr(profile, "enabled_modules", ()) or ())}
    service_modules = getattr(profile, "service_modules", None) or {}
    groups: dict[tuple[Domain, Path], list[ResourceItem]] = {}
    for spec in getattr(profile, "services", []) or []:
        if (single and spec.label != label) or service_modules.get(spec.label) not in enabled:
            continue
        target = service_plist_dir(profile, spec, plist_dir)
        domain: Domain = getattr(spec, "domain", "gui")
        normalized = spec.model_copy(update={"plist_dir": str(target)})
        groups.setdefault((domain, target), []).append(ResourceItem(id=spec.label, desired_state=normalized))
    host = getattr(profile, "host", None)
    anchor = getattr(host, "anchor", None) if host is not None else None
    anchor_exe = getattr(anchor, "executable", None) if anchor is not None else None
    anchors = [str(anchor_exe)] if anchor_exe else ()
    resolved_probe: DependentsProbe | None
    if dependents_probe is _UNSET_PROBE or (dependents_probe is None and anchors):
        resolved_probe = default_dependents_probe(runner if runner is not None else run_argv) if anchors else None
    else:
        resolved_probe = dependents_probe
    for (domain, target), items in groups.items():
        if any(item.id == label for item in items):
            adapter = LaunchdAdapter(
                target,
                runner=runner,
                domain=domain,
                managed_labels=[item.id for item in items],
                anchor_executables=anchors,
                dependents_probe=resolved_probe,
            )
            return adapter, items
    raise LookupError(f"{label} is declared but disabled by the profile's module gates")


def retire_legacy_services(
    adapter: LaunchdAdapter,
    labels: Sequence[str],
    *,
    dry_run: bool = False,
) -> list[str]:
    """Unload and remove any present retired legacy labels in ``adapter``'s domain; return acted labels."""
    retired: list[str] = []
    seen: set[str] = set()
    for raw in labels:
        label = str(raw).strip()
        if not label or label in seen:
            continue
        seen.add(label)
        if adapter.retire_label(label, dry_run=dry_run):
            retired.append(label)
    return retired


def deferred_retired_for(
    adapter: LaunchdAdapter,
    replacement_label: str,
    retired_labels: Sequence[str],
) -> list[tuple[str, DeferredReload]]:
    """Return deferred ``(legacy_label, DeferredReload)`` pairs blocking ``replacement_label``.

    When any retired legacy label for ``replacement_label`` is in ``adapter.deferred``, records a
    matching ``DeferredReload`` against ``replacement_label`` on ``adapter`` so callers do not
    bootstrap the replacement on top of the still-running legacy service.
    """
    deferred_map = adapter.deferred
    blocked: list[tuple[str, DeferredReload]] = []
    for raw in retired_labels:
        legacy = str(raw).strip()
        if legacy and legacy in deferred_map:
            blocked.append((legacy, deferred_map[legacy]))
    if blocked:
        adapter.defer_label(replacement_label, blocked[0][1])
    return blocked


@dataclass(frozen=True)
class DeclaredServiceTarget:
    """A caller-resolved exact label and explicit authority for retiring disabled services."""

    label: str
    plist_dir: Path | str | None = None
    domain: Domain = "gui"
    allow_undeclared_retire: bool = False


@dataclass(frozen=True)
class DeclaredServiceResult:
    """Result of one service operation, leaving CLI/status projection to the caller."""

    status: Literal["ok", "changed", "missing", "disabled", "deferred", "failed"]
    label: str
    verified: bool = False
    retired: tuple[str, ...] = ()
    actions: tuple[PlanAction, ...] = ()
    deferral: DeferredReload | None = None
    errors: tuple[str, ...] = ()


def reconcile_declared_service(
    profile: Any,
    intent: Literal["apply", "retire", "verify"],
    target_policy: DeclaredServiceTarget,
    *,
    dry_run: bool = False,
    runner: RunnerFn | None = None,
    dependents_probe: DependentsProbe | None = _UNSET_PROBE,
) -> DeclaredServiceResult:
    """Plan, apply, verify, or retire one exact profile label with launchd ownership checks."""
    if intent not in ("apply", "retire", "verify"):
        raise ValueError("Unknown declared service intent")
    label = _validate_label(target_policy.label)
    declared = [spec for spec in getattr(profile, "services", ()) or () if spec.label == label]
    if len(declared) > 1:
        raise ValueError(f"Duplicate declared service label: {label}")
    spec = declared[0] if declared else None
    reconcile = Reconciler()
    try:
        if spec is not None:
            adapter, desired = adapter_for_service(
                profile, label, runner=runner, dependents_probe=dependents_probe,
                plist_dir=target_policy.plist_dir, single=True,
            )
        else:
            raise LookupError(label)
    except LookupError:
        if intent != "retire" or not target_policy.allow_undeclared_retire:
            return DeclaredServiceResult("disabled" if spec else "missing", label)
        if spec is None:
            spec = ServiceSpec(label=label, domain=target_policy.domain, program_arguments=["/usr/bin/true"])
        anchor = getattr(getattr(getattr(profile, "host", None), "anchor", None), "executable", None)
        adapter = LaunchdAdapter(
            service_plist_dir(profile, spec, target_policy.plist_dir), runner=runner, domain=spec.domain,
            managed_labels=(label,), anchor_executables=(str(anchor),) if anchor else (), dependents_probe=dependents_probe,
        )
        desired = []
    try:
        if intent == "retire":
            changed = adapter.retire_label(label, dry_run=dry_run)
            if label in adapter.deferred:
                return DeclaredServiceResult("deferred", label, deferral=adapter.deferred[label])
            verified = not dry_run and not adapter.is_loaded(label) and not os.path.lexists(adapter._plist_path(label))
            status = "changed" if changed else "ok"
            return DeclaredServiceResult(status if dry_run or verified else "failed", label, verified)
        if intent == "verify":
            verified = adapter.verify(desired)
            return DeclaredServiceResult("ok" if verified else "failed", label, verified)
        retired_labels = tuple(dict.fromkeys(
            _validate_label(raw.strip()) for raw in (getattr(profile, "service_retired_labels", None) or {}).get(label, ())
            if raw.strip()
        ))
        active_labels = {item.label for item in getattr(profile, "services", ()) or ()}
        if active_labels.intersection(retired_labels):
            raise ValueError("Retired labels must not overlap declared services")
        retired = tuple(retire_legacy_services(adapter, retired_labels, dry_run=dry_run))
        if blocked := deferred_retired_for(adapter, label, retired_labels):
            return DeclaredServiceResult("deferred", label, retired=retired, deferral=blocked[0][1])
        if dry_run:
            plan = reconcile.plan(adapter, desired)
            return DeclaredServiceResult("changed" if plan.has_changes or retired else "ok", label,
                                         retired=retired, actions=tuple(plan.actions))
        report = reconcile.apply(adapter, desired)
        deferral = adapter.deferred.get(label)
        state = "deferred" if deferral else "failed" if not report.verified or report.errors else (
            "changed" if report.applied or retired else "ok"
        )
        return DeclaredServiceResult(state, label, report.verified, retired, tuple(report.applied), deferral, tuple(report.errors))
    except (OSError, RuntimeError) as exc:
        return DeclaredServiceResult("failed", label, errors=(str(exc),))


def retired_system_steps(
    retired_labels: Sequence[str],
    *,
    current_label: str,
    daemon_dir: Path | str = DEFAULT_DAEMON_DIR,
    runner: RunnerFn | None = None,
) -> list[PrivilegedStep]:
    """Build operator-only unload, absent-observation, and removal steps for owned residue.

    With no runner, only installed plists are evidence; with a runner, include loaded-only jobs.
    A failed or timed-out launchctl observation is not absence and prevents producing a runbook.
    """
    current_label = _validate_label(current_label)
    directory = Path(daemon_dir)
    observer = LaunchdAdapter(directory, domain="system", runner=runner) if runner is not None else None
    steps: list[PrivilegedStep] = []
    for label in dict.fromkeys(raw.strip() for raw in retired_labels):
        if not label or label == current_label:
            continue
        _validate_label(label)
        try:
            (directory / f"{label}.plist").lstat()
            present = True
        except FileNotFoundError:
            present = False
        loaded = observer.is_loaded(label) if observer is not None else False
        if present or loaded:
            spec = ServiceSpec(label=label, domain="system", program_arguments=["/usr/bin/true"])
            bootout, remove = privileged_uninstall_steps(spec, daemon_dir=str(directory))
            steps.extend((bootout, PrivilegedStep(
                ("/usr/bin/sudo", "/bin/launchctl", "print", f"system/{label}"),
                f"wait until retired {label} has left system", repeat_until_failure=True,
            ), remove))
    return steps


def render_runbook(steps: Sequence[PrivilegedStep]) -> str:
    """Render privileged steps as reviewable POSIX shell lines for the cutover runbook."""
    lines: list[str] = []
    for step in steps:
        command = shlex.join(step.argv)
        lines.append(f"# {step.purpose}")
        if step.repeat_until_failure:
            lines.append(f"while {command} >/dev/null 2>&1; do sleep 0.5; done")
        elif step.allow_failure:
            lines.append(f"{command} || printf '%s\\n' {shlex.quote('allowed failure: ' + step.purpose)} >&2")
        else:
            lines.append(command)
    return "\n".join(lines) + "\n"
