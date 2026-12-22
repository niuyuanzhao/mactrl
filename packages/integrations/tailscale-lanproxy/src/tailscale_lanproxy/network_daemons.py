"""Root network daemons: userspace tailscaled with SOCKS5, inetd-style sshd, and the SSH client Include.

Both daemons live in the system launchd domain so they run before any GUI
login. The platform never runs sudo: installs, logins and stray-process cleanup
are returned as explicit privileged steps. Checks only read launchd state,
socket reachability and CLI status.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import socket
import sys
import time
from types import SimpleNamespace
from typing import Any

from mpcore.fs import write_file_locked
from mpcore.launchd import (
    DEFAULT_DAEMON_DIR,
    LaunchdAdapter,
    PrivilegedStep,
    ServiceSpec,
    default_dependents_probe,
    deferred_retired_for,
    plist_matches_spec,
    privileged_install_steps,
    render_runbook,
    retire_legacy_services,
    retired_system_steps,
    stage_system_plist,
)
from mpcore.paths import default_cache_dir_str, default_state_dir_str
from mpcore.plugin_manifest import (
    expand_templates,
    load_packaged_plugin_yaml,
    load_service_profile_bundle,
    phase_result_dict,
    project_wrapper_manifest,
)
from mpcore.process import ProcessResult, run_argv
from mpcore.reconcile import PlanAction, Reconciler, ResourceItem
from mpcore.resource import ResourceSpec, SnapshotLoader

RunnerFn = Callable[[Sequence[str]], ProcessResult]
ProbeFn = Callable[[int], bool]
_SUDO = "/usr/bin/sudo"
_MANAGED_MARKER = "macos-platform ssh_config.d"
_DEFAULT_AGENT_DIR = "~/Library/LaunchAgents"
_DEFAULT_STAGING_DIR = default_state_dir_str("launchd-daemons")
_HOST_DIR_ENVS = ("MACTRL_HOST_DIR", "MACOS_PLATFORM_HOST_DIR")
_HOST_SETTINGS_FILE = "host.yaml"
_CODECS = {".yaml": "yaml", ".yml": "yaml", ".json": "json", ".toml": "toml"}


def _expand(path: str) -> Path:
    """Expand a leading '~/' against the current user's home; other paths must be absolute."""
    if path.startswith("~/"):
        return Path(os.path.expanduser(path))
    candidate = Path(path)
    if not candidate.is_absolute():
        raise ValueError(f"expected an absolute path or '~/': {path!r}")
    return candidate


def _resolve_path(text: str, base: Path | None) -> Path:
    """Expand '~/' and anchor relative paths at base when given."""
    if text.startswith("~/"):
        return Path(os.path.expanduser(text))
    path = Path(text)
    if path.is_absolute() or base is None:
        return path
    return base / path


def _strip_marker_blocks(text: str, markers: Sequence[str]) -> str:
    """Remove every block delimited by `# >>> marker >>>` ... `# <<< marker <<<`."""
    begins = {f"# >>> {marker} >>>" for marker in markers}
    ends = {f"# <<< {marker} <<<" for marker in markers}
    out: list[str] = []
    skipping = False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if not skipping and stripped in begins:
            skipping = True
            continue
        if skipping:
            if stripped in ends:
                skipping = False
            continue
        out.append(line)
    if skipping:
        raise ValueError("unterminated managed block")
    return "".join(out)


def _plist_dir_for(profile: Any, spec: ServiceSpec) -> Path:
    """Where a spec's plist lives: its plist_dir, else /Library/LaunchDaemons (system) or <state_dir>/launchd."""
    if spec.plist_dir:
        return _expand(spec.plist_dir) if spec.plist_dir.startswith("~/") else Path(spec.plist_dir)
    if spec.domain == "system":
        return Path(DEFAULT_DAEMON_DIR)
    state_dir = getattr(profile, "state_dir", None)
    if state_dir:
        return _expand(str(state_dir)) / "launchd"
    return _expand(_DEFAULT_AGENT_DIR)


def _retired_labels_for(profile: Any, label: str) -> tuple[str, ...]:
    mapping = getattr(profile, "service_retired_labels", None)
    if not isinstance(mapping, Mapping):
        return ()
    raw = mapping.get(label)
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return ()
    return tuple(str(item).strip() for item in raw if str(item).strip())


def _retired_system_uninstall_steps(profile: Any, spec: ServiceSpec) -> list[PrivilegedStep]:
    return retired_system_steps(
        _retired_labels_for(profile, spec.label),
        current_label=spec.label,
        daemon_dir=_plist_dir_for(profile, spec),
    )


def _flag(spec: ServiceSpec, name: str) -> str | None:
    prefix = f"--{name}="
    for arg in spec.program_arguments:
        if arg.startswith(prefix):
            return arg[len(prefix):]
    return None


def port_reachable(port: int, host: str = "127.0.0.1", timeout: float = 1.0) -> bool:
    """True when a TCP connection to host:port succeeds (no payload is sent)."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


@dataclass
class DaemonCheck:
    """Read-only daemon state."""

    loaded: bool
    listening: bool
    logged_in: bool | None = None
    notes: list[str] = field(default_factory=list)


def tailscaled_check(
    spec: ServiceSpec,
    *,
    cli: str = "/opt/homebrew/bin/tailscale",
    runner: RunnerFn = run_argv,
    probe: Callable[[int], bool] = port_reachable,
) -> DaemonCheck:
    """Daemon loaded, SOCKS5 port reachable, and the tailnet state logged in."""
    socks = _flag(spec, "socks5-server")
    socket_path = _flag(spec, "socket")
    if socks is None or socket_path is None:
        raise ValueError("the tailscaled spec needs --socks5-server= and --socket= arguments")
    port = int(socks.rpartition(":")[2])
    loaded = runner(["/bin/launchctl", "print", f"system/{spec.label}"]).returncode == 0
    listening = probe(port)
    status = runner([cli, f"--socket={socket_path}", "status"])
    state = DaemonCheck(loaded, listening, status.returncode == 0)
    if listening and not state.logged_in:
        state.notes.append(f"SOCKS5 is up but the tailnet is not logged in: run `sudo {cli} --socket={socket_path} up`")
    return state


_ERE_SPECIAL = frozenset(r".^$*+?()[]{}|\\")


def _escape_posix_ere(literal: str) -> str:
    """Escape only POSIX ERE metacharacters; never escape `-` or `/` (macOS pgrep rejects redundant escapes)."""
    return "".join(f"\\{ch}" if ch in _ERE_SPECIAL else ch for ch in literal)


def _loaded_system_pid(label: str, runner: RunnerFn) -> str | None:
    state = runner(["/bin/launchctl", "print", f"system/{label}"])
    match = re.search(r"^\s*pid = (\d+)", state.stdout.decode("utf-8", "replace"), re.M)
    return match.group(1) if match else None


def tailscaled_install_steps(
    spec: ServiceSpec,
    *,
    staging_dir: Path,
    runner: RunnerFn = run_argv,
    binary_exists: Callable[[str], bool] | None = None,
    retired_labels: Sequence[str] = (),
) -> list[PrivilegedStep]:
    """Root steps: install plist, boot out previous daemon, stop stray instances by PID, then bootstrap.

    Verifies that the configured `tailscaled` binary exists and is executable before
    emitting steps. Strays are discovered read-only via `pgrep -f` on the exact
    `--state=` flag (escaped for POSIX ERE) and killed by explicit PID *after*
    `bootout` (and its unload wait) and *before* `bootstrap`. PIDs owned by the current
    or retired launchd labels are excluded and every kill uses ``allow_failure=True`` so
    an already-exited PID (ESRCH) never aborts the runbook before ``bootstrap``.
    """
    binary = spec.program_arguments[0]
    check_bin = binary_exists if binary_exists is not None else (lambda path: Path(path).is_file() and os.access(path, os.X_OK))
    if not check_bin(binary):
        raise FileNotFoundError(f"tailscaled executable not found or not executable: {binary}")
    state_flag = next((arg for arg in spec.program_arguments if arg.startswith("--state=")), None)
    if state_flag is None:
        raise ValueError("the tailscaled spec needs a --state= argument")
    steps = privileged_install_steps(spec, stage_system_plist(spec, staging_dir))
    listing = runner(["/usr/bin/pgrep", "-f", _escape_posix_ere(state_flag)]).stdout.decode().split()
    owned_pids: set[str] = set()
    for managed_label in (spec.label, *retired_labels):
        clean_label = str(managed_label).strip()
        if not clean_label:
            continue
        pid = _loaded_system_pid(clean_label, runner)
        if pid is not None:
            owned_pids.add(pid)
    stray_steps = [
        PrivilegedStep(
            (_SUDO, "/bin/kill", pid),
            f"stop stray tailscaled pid {pid} using {state_flag}",
            allow_failure=True,
        )
        for pid in listing
        if pid.isdigit() and pid not in owned_pids
    ]
    if stray_steps:
        # Insert after bootout + unload wait, immediately before the final bootstrap step.
        insert_at = max(len(steps) - 1, 0)
        steps[insert_at:insert_at] = stray_steps
    return steps


def tailscaled_login_step(spec: ServiceSpec, *, cli: str = "/opt/homebrew/bin/tailscale") -> PrivilegedStep:
    """Interactive one-time tailnet login for a fresh state directory (prints an authorization URL)."""
    return PrivilegedStep((_SUDO, cli, f"--socket={_flag(spec, 'socket')}", "up"),
                          "log the userspace tailscaled into the tailnet once")


def sshd_check(spec: ServiceSpec, *, runner: RunnerFn = run_argv,
               probe: Callable[[int], bool] = port_reachable) -> DaemonCheck:
    """Socket-activated sshd: loaded in the system domain and its port accepting connections."""
    ports = [listener.sock_service_name for value in spec.sockets.values()
             for listener in (value if isinstance(value, list) else [value]) if listener.sock_service_name]
    if not ports or not ports[0].isdigit():
        raise ValueError("the sshd spec needs a numeric SockServiceName")
    loaded = runner(["/bin/launchctl", "print", f"system/{spec.label}"]).returncode == 0
    return DaemonCheck(loaded, probe(int(ports[0])))


def sshd_install_steps(spec: ServiceSpec, *, staging_dir: Path) -> list[PrivilegedStep]:
    """Root steps that install and load the socket-activated sshd."""
    return privileged_install_steps(spec, stage_system_plist(spec, staging_dir))


def render_ssh_include(config_text: str, include_glob: str, *, retired_markers: Sequence[str] = ()) -> str:
    """SSH client config with exactly one managed Include block first (Include must precede any Host block)."""
    if not include_glob or any(ch in include_glob for ch in "\n\r"):
        raise ValueError("include_glob must be a single line")
    quoted = f'"{include_glob}"' if " " in include_glob else include_glob
    try:
        body = _strip_marker_blocks(config_text, [_MANAGED_MARKER, *retired_markers]).lstrip("\n")
    except ValueError:
        raise ValueError("unterminated managed block in the SSH client config") from None
    block = f"# >>> {_MANAGED_MARKER} >>>\nInclude {quoted}\n# <<< {_MANAGED_MARKER} <<<\n"
    return block + ("\n" + body if body else "")


def apply_ssh_include(config: Path, include_glob: str, *, retired_markers: Sequence[str] = (),
                      dry_run: bool = False) -> bool:
    """Rewrite ~/.ssh/config with the managed Include block (0600, atomic); True when it changes."""
    current = config.read_text(encoding="utf-8") if config.is_file() else ""
    rendered = render_ssh_include(current, include_glob, retired_markers=retired_markers)
    if rendered == current:
        return False
    if not dry_run:
        config.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_file_locked(config, rendered.encode("utf-8"), file_mode=0o600)
    return True


class NetworkCommandError(Exception):
    """A profile declaration a network command needs is missing; the message says which."""


@dataclass(frozen=True)
class _SshView:
    config: str = "~/.ssh/config"
    include_glob: str = ""
    retired_markers: tuple[str, ...] = ()


@dataclass(frozen=True)
class _HostView:
    tailscaled_label: str = "org.macos-platform.tailscaled"
    lanproxy_label: str = "org.macos-platform.lanproxy"
    sshd_label: str = "org.macos-platform.sshd"
    anchor_executable: str | None = None
    staging_dir: str = _DEFAULT_STAGING_DIR
    ssh: _SshView | None = None


def _host_dir_from_profile(profile: Any, *, profile_dir: Path | None = None) -> Path | None:
    for env_name in _HOST_DIR_ENVS:
        override = (os.environ.get(env_name) or "").strip()
        if override:
            return Path(override).expanduser()
    machine = getattr(profile, "machine", None)
    for attr in ("host_dir", "packages_dir", "shell_dir"):
        value = getattr(machine, attr, None)
        if value:
            path = Path(value).expanduser()
            if profile_dir is not None:
                path = (profile_dir / path).resolve()
            return path if attr == "host_dir" else path.parent / "host"
    return None


def _load_raw_mapping(path: Path) -> dict[str, Any]:
    codec = _CODECS.get(path.suffix.lower())
    if codec is None:
        raise ValueError(f"expected a .yaml, .yml, .json or .toml config file: {path}")
    loaded = SnapshotLoader(ResourceSpec(path=path, codec=codec)).load().value
    if not isinstance(loaded, Mapping):
        raise ValueError(f"expected a mapping in {path}")
    return dict(loaded)


def _anchor_executable_from_mapping(anchor: Mapping[str, Any]) -> str | None:
    if not anchor:
        return None
    app_path = str(anchor.get("app_path") or "~/Applications/Platform Host.app")
    exe_name = str(anchor.get("executable_name") or "platform-host")
    return str(_expand(app_path) / "Contents" / "MacOS" / exe_name)


def _view_from_mapping(raw: Mapping[str, Any]) -> _HostView:
    labels = raw.get("labels") if isinstance(raw.get("labels"), Mapping) else {}
    anchor = raw.get("anchor") if isinstance(raw.get("anchor"), Mapping) else {}
    ssh_raw = raw.get("ssh") if isinstance(raw.get("ssh"), Mapping) else None
    ssh = None
    if ssh_raw is not None and ssh_raw.get("include_glob"):
        ssh = _SshView(
            config=str(ssh_raw.get("config") or "~/.ssh/config"),
            include_glob=str(ssh_raw["include_glob"]),
            retired_markers=tuple(str(m) for m in (ssh_raw.get("retired_markers") or ())),
        )
    return _HostView(
        tailscaled_label=str(labels.get("tailscaled") or "org.macos-platform.tailscaled"),
        lanproxy_label=str(labels.get("lanproxy") or "org.macos-platform.lanproxy"),
        sshd_label=str(labels.get("sshd") or "org.macos-platform.sshd"),
        anchor_executable=_anchor_executable_from_mapping(anchor),
        staging_dir=str(raw.get("staging_dir") or _DEFAULT_STAGING_DIR),
        ssh=ssh,
    )


def _view_from_object(host: Any) -> _HostView:
    labels = getattr(host, "labels", None)
    anchor = getattr(host, "anchor", None)
    anchor_exe = getattr(anchor, "executable", None) if anchor is not None else None
    ssh_obj = getattr(host, "ssh", None)
    ssh = None
    if ssh_obj is not None:
        ssh = _SshView(
            config=str(getattr(ssh_obj, "config", "~/.ssh/config")),
            include_glob=str(getattr(ssh_obj, "include_glob", "")),
            retired_markers=tuple(getattr(ssh_obj, "retired_markers", ()) or ()),
        )
    return _HostView(
        tailscaled_label=str(getattr(labels, "tailscaled", "org.macos-platform.tailscaled")),
        lanproxy_label=str(getattr(labels, "lanproxy", "org.macos-platform.lanproxy")),
        sshd_label=str(getattr(labels, "sshd", "org.macos-platform.sshd")),
        anchor_executable=str(anchor_exe) if anchor_exe is not None else None,
        staging_dir=str(getattr(host, "staging_dir", _DEFAULT_STAGING_DIR)),
        ssh=ssh,
    )


def _network_host(profile: Any) -> tuple[_HostView, Path | None]:
    directory = _host_dir_from_profile(profile)
    base = directory if directory is not None and (directory / _HOST_SETTINGS_FILE).is_file() else None
    settings = getattr(profile, "host", None)
    if settings is not None:
        if isinstance(settings, Mapping):
            return _view_from_mapping(settings), base
        return _view_from_object(settings), base
    if base is None:
        raise NetworkCommandError("no host settings: declare machine.host_dir with a host.yaml")
    return _view_from_mapping(_load_raw_mapping(base / _HOST_SETTINGS_FILE)), base


def _service_gate_allows(profile: Any, label: str) -> bool:
    """True when no module gate disables `label` on `profile`."""
    gates = getattr(profile, "service_modules", None)
    if not isinstance(gates, Mapping):
        return True
    gate = gates.get(label)
    if not gate:
        return True
    enabled = set(getattr(profile, "enabled_modules", ()) or ())
    return gate in enabled


def _find_declared_service(profile: Any, label: str) -> ServiceSpec | None:
    for spec in getattr(profile, "services", []):
        if spec.label == label:
            return spec
    return None


@dataclass(frozen=True)
class NetworkIntent:
    """Typed network daemon command intent parsed once for CLI and phase callers."""

    command: str
    check_only: bool = False
    client_only: bool = False
    uninstall: bool = False
    dry_run: bool = False
    json_output: bool = False

    @property
    def read_only(self) -> bool:
        """True when neither SSH Include nor root staging may be mutated."""
        return self.dry_run or self.check_only


@dataclass(frozen=True)
class _CommandDescriptor:
    name: str
    usage: str
    help: str
    allow_check: bool = False
    allow_client_only: bool = False
    allow_uninstall: bool = False


_COMMAND_DESCRIPTORS: dict[str, _CommandDescriptor] = {
    "tailscale": _CommandDescriptor(
        name="tailscale",
        usage="usage: tailscale-lanproxy tailscale [--check] [--dry-run] [--json]",
        help="Reconcile SSH Include and check/print tailscaled root steps.",
        allow_check=True,
    ),
    "lanproxy": _CommandDescriptor(
        name="lanproxy",
        usage="usage: tailscale-lanproxy lanproxy [uninstall] [--dry-run] [--json]",
        help="Install, verify, or uninstall the lanproxy LaunchAgent.",
        allow_uninstall=True,
    ),
    "ssh": _CommandDescriptor(
        name="ssh",
        usage="usage: tailscale-lanproxy ssh [--check] [--client-only] [--dry-run] [--json]",
        help="Reconcile SSH client Include and check/print sshd root steps.",
        allow_check=True,
        allow_client_only=True,
    ),
}


def _parse_network_intent(name: str, argv: Sequence[str]) -> NetworkIntent | None:
    desc = _COMMAND_DESCRIPTORS[name]
    check_only = False
    client_only = False
    uninstall = False
    dry_run = False
    json_output = False
    for token in argv:
        if token == "--dry-run":
            dry_run = True
        elif token == "--json":
            json_output = True
        elif token == "--check" and desc.allow_check:
            check_only = True
        elif token == "--client-only" and desc.allow_client_only:
            client_only = True
        elif token == "uninstall" and desc.allow_uninstall and not uninstall:
            uninstall = True
        else:
            return None
    return NetworkIntent(
        command=name,
        check_only=check_only,
        client_only=client_only,
        uninstall=uninstall,
        dry_run=dry_run,
        json_output=json_output,
    )


def _emit_phase_result(
    result: Mapping[str, Any],
    *,
    json_output: bool,
    out: Callable[[str], None],
) -> None:
    if json_output:
        out(json.dumps(dict(result), ensure_ascii=False))
        return
    for action in result.get("actions") or ():
        out(str(action))
    for warning in result.get("warnings") or ():
        out(f"warning: {warning}")
    message = str(result.get("message") or "")
    if message and (result.get("status") in ("failed", "skipped") or not result.get("actions")):
        out(message)


def _reconcile_ssh_include(host: _HostView, base: Path | None, *, read_only: bool) -> tuple[list[str], bool]:
    if host.ssh is None or not host.ssh.include_glob:
        return [], False
    glob = str(_resolve_path(host.ssh.include_glob, base)) if base else host.ssh.include_glob
    changed = apply_ssh_include(
        _expand(host.ssh.config),
        glob,
        retired_markers=host.ssh.retired_markers,
        dry_run=read_only,
    )
    verb = "would write" if (read_only and changed) else ("written" if changed else "already present")
    return [f"SSH client Include {verb} in {host.ssh.config}"], changed and not read_only


def _evaluate_system_daemon(
    profile: Any,
    host: _HostView,
    spec: ServiceSpec,
    intent: NetworkIntent,
    *,
    actions: list[str],
    warnings: list[str],
    changed_any: bool,
    runner: RunnerFn,
    probe: ProbeFn | None,
) -> dict[str, Any]:
    check_port = probe or port_reachable
    is_tailscale = intent.command == "tailscale"
    state = (
        tailscaled_check(spec, runner=runner, probe=check_port)
        if is_tailscale
        else sshd_check(spec, runner=runner, probe=check_port)
    )
    installed = _plist_dir_for(profile, spec) / f"{spec.label}.plist"
    retire_steps = _retired_system_uninstall_steps(profile, spec)
    if plist_matches_spec(installed, spec) and state.loaded and state.listening and not retire_steps:
        current_msg = (
            f"{spec.label} is current and its SOCKS5 port is listening"
            if is_tailscale
            else f"{spec.label} is current and listening"
        )
        actions.append(current_msg)
        rc, message = 0, ""
    elif intent.dry_run:
        actions.append(f"would stage root install steps for {spec.label}")
        rc, message = 0, ""
    elif intent.check_only:
        actions.append(f"{spec.label} needs root to install or reload (run `mactrl {intent.command}`)")
        rc = 1
        message = (
            f"{spec.label} is not current or SOCKS5 is not listening"
            if is_tailscale
            else f"{spec.label} is not current or listening"
        )
    else:
        staging = _expand(host.staging_dir)
        install = (
            tailscaled_install_steps(
                spec,
                staging_dir=staging,
                runner=runner,
                retired_labels=_retired_labels_for(profile, spec.label),
            )
            if is_tailscale
            else sshd_install_steps(spec, staging_dir=staging)
        )
        actions.append(f"{spec.label} needs root to install or reload; run:")
        actions.append(render_runbook([*retire_steps, *install]).rstrip("\n"))
        rc = 1
        message = f"{spec.label} needs root install or reload"
    if is_tailscale and state.listening and not state.logged_in:
        if intent.json_output:
            warnings.append("the tailnet is not logged in yet")
        actions.append("the tailnet is not logged in yet; run once:")
        actions.append(render_runbook([tailscaled_login_step(spec)]).rstrip("\n"))
    status = "failed" if rc != 0 else ("changed" if changed_any else "ok")
    return phase_result_dict(status=status, message=message, actions=actions, warnings=warnings, exit_code=rc)


def _execute_lanproxy_intent(
    profile: Any,
    host: _HostView,
    intent: NetworkIntent,
    *,
    runner: RunnerFn,
    probe: ProbeFn | None,
    sleep: Callable[[float], None],
) -> dict[str, Any]:
    spec = _find_declared_service(profile, host.lanproxy_label)
    if spec is None:
        if intent.json_output or intent.dry_run:
            return phase_result_dict(
                status="skipped",
                message=f"no {host.lanproxy_label} service declared in profile",
            )
        raise NetworkCommandError(f"the profile declares no service {host.lanproxy_label!r}")
    if not intent.uninstall and not _service_gate_allows(profile, spec.label):
        return phase_result_dict(status="skipped", message=f"{spec.label} is disabled by module gate")
    target = _plist_dir_for(profile, spec)
    anchors = [host.anchor_executable] if host.anchor_executable else []
    adapter = LaunchdAdapter(
        target,
        runner=runner,
        managed_labels=[spec.label],
        anchor_executables=anchors,
        dependents_probe=default_dependents_probe(runner),
    )
    if intent.uninstall:
        if not (target / f"{spec.label}.plist").exists() and not adapter.is_loaded(spec.label):
            return phase_result_dict(status="ok", actions=[f"{spec.label} is not installed"])
        if intent.dry_run:
            return phase_result_dict(status="ok", actions=[f"would remove {spec.label}"])
        adapter.apply_action(PlanAction(op="remove", id=spec.label, reason="lanproxy uninstall"))
        return phase_result_dict(status="changed", actions=[f"{spec.label} removed"])
    desired = spec.model_copy(update={"plist_dir": str(target)})
    retired_labels = _retired_labels_for(profile, spec.label)
    if intent.dry_run:
        retired = retire_legacy_services(adapter, retired_labels, dry_run=True) if retired_labels else []
        plan = Reconciler().plan(adapter, [ResourceItem(id=spec.label, desired_state=desired)])
        dry_actions = [f"would retire legacy LaunchAgent {label}" for label in retired]
        dry_actions.append(f"would install or reload {spec.label}" if plan.has_changes else f"{spec.label} is current")
        return phase_result_dict(status="ok", actions=dry_actions)
    actions: list[str] = []
    warnings: list[str] = []
    retired = retire_legacy_services(adapter, retired_labels, dry_run=False) if retired_labels else []
    if retired:
        actions.extend(f"retired legacy LaunchAgent {label}" for label in retired)
    blocked_retired = deferred_retired_for(adapter, spec.label, retired_labels) if retired_labels else []
    if blocked_retired:
        legacy_label, deferral = blocked_retired[0]
        msg = (
            f"{spec.label}: deferred because retired legacy service {legacy_label} "
            f"(anchor pid={deferral.anchor_pid}, dependents={deferral.dependents}) is still active"
        )
        return phase_result_dict(status="failed", message=msg, actions=actions, warnings=warnings, exit_code=1)
    check_port = probe or port_reachable
    socks = _flag(spec, "socks-port")
    if socks and socks.isdigit() and not check_port(int(socks)):
        warnings.append(f"SOCKS5 port {socks} is not listening; start the userspace tailscaled first or requests get 502")
    report = Reconciler().apply(adapter, [ResourceItem(id=spec.label, desired_state=desired)])
    if spec.label in adapter.deferred:
        msg = f"{spec.label}: new definition written; not reloaded while processes outside its anchor depend on it"
        return phase_result_dict(status="failed", message=msg, actions=actions, warnings=warnings, exit_code=1)
    if report.errors or not report.verified:
        msg = f"{spec.label} did not converge: {'; '.join(report.errors) or 'not running after reload'}"
        return phase_result_dict(status="failed", message=msg, actions=actions, warnings=warnings, exit_code=1)
    listen_raw = _flag(spec, "port")
    listen_port = int(listen_raw) if listen_raw and listen_raw.isdigit() else 8899
    listening = False
    for attempt in range(8):
        if check_port(listen_port):
            listening = True
            break
        if attempt < 7:
            sleep(0.5)
    if not listening:
        msg = f"{spec.label}: port {listen_port} is not listening after reload; inspect stderr log and launchctl print"
        return phase_result_dict(status="failed", message=msg, actions=actions, warnings=warnings, exit_code=1)
    changed = bool(report.applied or retired)
    actions.append(f"{spec.label} {'installed' if report.applied else 'is current and running'} (127.0.0.1:{listen_port})")
    return phase_result_dict(status="changed" if changed else "ok", actions=actions, warnings=warnings)


def _execute_network_intent(
    profile: Any,
    intent: NetworkIntent,
    *,
    runner: RunnerFn = run_argv,
    probe: ProbeFn | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    host, base = _network_host(profile)
    if intent.command == "lanproxy":
        return _execute_lanproxy_intent(profile, host, intent, runner=runner, probe=probe, sleep=sleep)
    if intent.command == "tailscale":
        spec = _find_declared_service(profile, host.tailscaled_label)
        if spec is None or not _service_gate_allows(profile, spec.label):
            if intent.check_only or intent.json_output:
                reason = (
                    f"{host.tailscaled_label} is disabled by module gate"
                    if spec is not None
                    else f"no {host.tailscaled_label} service declared in profile"
                )
                return phase_result_dict(status="skipped", message=reason)
            if spec is None:
                raise NetworkCommandError(f"the profile declares no service {host.tailscaled_label!r}")
        actions, changed_any = _reconcile_ssh_include(host, base, read_only=intent.read_only)
        return _evaluate_system_daemon(
            profile, host, spec, intent, actions=actions, warnings=[], changed_any=changed_any, runner=runner, probe=probe
        )
    actions, changed_any = _reconcile_ssh_include(host, base, read_only=intent.read_only)
    spec = _find_declared_service(profile, host.sshd_label)
    if intent.client_only:
        if not actions:
            return phase_result_dict(status="skipped", message="SSH client Include is not configured")
        return phase_result_dict(status="changed" if changed_any else "ok", actions=actions)
    if spec is not None and not _service_gate_allows(profile, spec.label):
        spec = None
    if spec is None:
        if not actions:
            return phase_result_dict(status="skipped", message="SSH client Include and sshd are not configured")
        return phase_result_dict(status="changed" if changed_any else "ok", actions=actions)
    return _evaluate_system_daemon(
        profile, host, spec, intent, actions=actions, warnings=[], changed_any=changed_any, runner=runner, probe=probe
    )


def _run_network_intent(
    profile: Any,
    intent: NetworkIntent,
    *,
    runner: RunnerFn = run_argv,
    probe: ProbeFn | None = None,
    out: Callable[[str], None] = lambda line: print(line, flush=True),
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    result = _execute_network_intent(profile, intent, runner=runner, probe=probe, sleep=sleep)
    _emit_phase_result(result, json_output=intent.json_output, out=out)
    return int(result["exit_code"])


def _run_network_argv(
    profile: Any,
    name: str,
    argv: Sequence[str],
    *,
    runner: RunnerFn = run_argv,
    probe: ProbeFn | None = None,
    out: Callable[[str], None] = lambda line: print(line, flush=True),
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    intent = _parse_network_intent(name, argv)
    if intent is None:
        out(_COMMAND_DESCRIPTORS[name].usage)
        return 2
    return _run_network_intent(profile, intent, runner=runner, probe=probe, out=out, sleep=sleep)


def tailscale_command(
    profile: Any, argv: Sequence[str], *, runner: RunnerFn = run_argv, probe: ProbeFn | None = None,
    out: Callable[[str], None] = lambda line: print(line, flush=True),
) -> int:
    """Reconcile the SSH client Include and check/print privileged tailscaled steps until current."""
    return _run_network_argv(profile, "tailscale", argv, runner=runner, probe=probe, out=out)


def lanproxy_command(
    profile: Any, argv: Sequence[str], *, runner: RunnerFn = run_argv, probe: ProbeFn | None = None,
    out: Callable[[str], None] = lambda line: print(line, flush=True),
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Install, verify, or uninstall the user-domain lanproxy LaunchAgent."""
    return _run_network_argv(profile, "lanproxy", argv, runner=runner, probe=probe, out=out, sleep=sleep)


def ssh_command(
    profile: Any, argv: Sequence[str], *, runner: RunnerFn = run_argv, probe: ProbeFn | None = None,
    out: Callable[[str], None] = lambda line: print(line, flush=True),
) -> int:
    """Reconcile ~/.ssh/config Include and check/print privileged steps for socket-activated sshd."""
    return _run_network_argv(profile, "ssh", argv, runner=runner, probe=probe, out=out)


def _dispatch_intent(
    profile: Any,
    intent: NetworkIntent,
    *,
    runner: RunnerFn = run_argv,
    probe: ProbeFn | None = None,
    out: Callable[[str], None] = lambda line: print(line, flush=True),
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    try:
        return _run_network_intent(profile, intent, runner=runner, probe=probe, out=out, sleep=sleep)
    except (NetworkCommandError, ModuleNotFoundError, FileNotFoundError, ValueError) as exc:
        if intent.json_output:
            out(json.dumps(phase_result_dict(status="failed", message=str(exc), exit_code=1), ensure_ascii=False))
        else:
            print(f"mactrl {intent.command}: {exc}", file=sys.stderr, flush=True)
        return 1


def network_macctl_command(
    profile: Any,
    name: str,
    argv: Sequence[str],
    *,
    runner: RunnerFn | None = None,
    probe: ProbeFn | None = None,
    out: Callable[[str], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Dispatch forwarded legacy network verbs (`tailscale`, `lanproxy`, `ssh`); returns exit code."""
    emit = out or (lambda line: print(line, flush=True))
    run = runner or run_argv
    if name not in _COMMAND_DESCRIPTORS:
        emit(f"tailscale_lanproxy.network_daemons does not handle {name!r}; known: lanproxy, ssh, tailscale")
        return 2
    intent = _parse_network_intent(name, argv)
    if intent is None:
        emit(_COMMAND_DESCRIPTORS[name].usage)
        return 2
    return _dispatch_intent(profile, intent, runner=run, probe=probe, out=emit, sleep=sleep)


_WRAPPER_MANIFEST_EXTRAS: dict[str, Any] = {
    "name": "network-daemons",
    "cli_commands": {
        "tailscale": {"usage": "tailscale-lanproxy --config CONFIG tailscale [--check] [--dry-run] [--json]"},
        "lanproxy": {"usage": "tailscale-lanproxy --config CONFIG lanproxy [uninstall] [--dry-run] [--json]"},
        "ssh": {"usage": "tailscale-lanproxy --config CONFIG ssh [--check] [--client-only] [--dry-run] [--json]"},
    },
    "requires": {"python": ["tailscale-lanproxy>=0.1.0"]},
    "launch_agents": [
        {"label": "org.macos-platform.lanproxy", "domain": "gui", "module": "tailscale_lanproxy.socks_forward"},
    ],
    "launch_daemons": [
        {"label": "org.macos-platform.tailscaled", "domain": "system"},
        {"label": "org.macos-platform.sshd", "domain": "system"},
    ],
}


def wrapper_manifest() -> dict[str, Any]:
    """Return Tailscale & LANProxy's declarative standalone wrapper manifest projected from packaged v2 YAML."""
    return project_wrapper_manifest(
        load_packaged_plugin_yaml("tailscale_lanproxy"),
        extras=_WRAPPER_MANIFEST_EXTRAS,
    )


def _load_standalone_profile(config_path: Path) -> SimpleNamespace:
    resolved_cfg = config_path.expanduser().resolve()
    raw = _load_raw_mapping(resolved_cfg)
    raw_services = raw.get("services")
    if raw_services is not None and not isinstance(raw_services, list):
        raise ValueError("config 'services' must be a list of launchd service definitions")

    machine = dict(raw["machine"]) if isinstance(raw.get("machine"), Mapping) else {}
    host_dir = _host_dir_from_profile(SimpleNamespace(machine=SimpleNamespace(**machine)),
                                      profile_dir=resolved_cfg.parent)
    host_vars = {"host_dir": str(host_dir.resolve())} if host_dir is not None else {}
    host_raw = raw.get("host")
    if not isinstance(host_raw, Mapping):
        host_file = host_dir / _HOST_SETTINGS_FILE if host_dir is not None else None
        host_raw = _load_raw_mapping(host_file) if host_file is not None and host_file.is_file() else raw

    bundle = load_service_profile_bundle(resolved_cfg, strict=True, raw={
        **raw, "host": expand_templates(host_raw, host_vars), "machine": {**machine, **host_vars},
        "state_dir": raw.get("state_dir") or default_state_dir_str(),
        "cache_dir": raw.get("cache_dir") or default_cache_dir_str(),
        "services": expand_templates(raw_services or [], host_vars),
    })
    assert bundle is not None  # An explicit resolved profile path and mapping were supplied.
    variables = {**bundle.variables, **host_vars}
    for service in expand_templates(raw_services or [], variables):
        # The shared projection can skip invalid entries; standalone commands reject them.
        if isinstance(service, Mapping):
            service = {key: value for key, value in service.items() if key not in ("module", "anchored", "require_paths")}
        ServiceSpec.model_validate(service)
    return SimpleNamespace(
        services=bundle.services, host=expand_templates(host_raw, variables), machine=bundle.machine,
        state_dir=bundle.state_dir, cache_dir=bundle.cache_dir, enabled_modules=bundle.enabled_modules,
        service_modules=bundle.service_modules, service_retired_labels=bundle.service_retired_labels,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: RunnerFn = run_argv,
    probe: ProbeFn | None = None,
    out: Callable[[str], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Standalone CLI for `tailscale`, `lanproxy`, `ssh`, and `--wrapper-manifest`."""
    parser = argparse.ArgumentParser(prog="tailscale_lanproxy.network_daemons", description=__doc__)
    parser.add_argument("--wrapper-manifest", action="store_true", help="Print the wrapper manifest JSON and exit.")
    parser.add_argument("--config", type=Path, help="Path to standalone YAML/JSON/TOML config (services + host).")
    sub = parser.add_subparsers(dest="command")
    for desc in _COMMAND_DESCRIPTORS.values():
        cmd_p = sub.add_parser(desc.name, help=desc.help)
        if desc.allow_uninstall:
            cmd_p.add_argument("action", nargs="?", choices=("uninstall",), default=None)
        if desc.allow_check:
            cmd_p.add_argument("--check", action="store_true", help="Read-only check without writing or staging.")
        if desc.allow_client_only:
            cmd_p.add_argument(
                "--client-only",
                action="store_true",
                help="Reconcile only the SSH client Include; never report the sshd root runbook.",
            )
        cmd_p.add_argument("--dry-run", action="store_true", help=f"Report planned {desc.name} changes without writing.")
        cmd_p.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON output.")

    args = parser.parse_args(list(argv) if argv is not None else sys.argv[1:])
    emit = out or (lambda line: print(line, flush=True))
    if args.wrapper_manifest:
        emit(json.dumps(wrapper_manifest(), ensure_ascii=False, indent=2))
        return 0
    if args.command is None:
        parser.error("a subcommand is required (or pass --wrapper-manifest)")
    if args.config is None:
        parser.error("--config PATH is required for network daemon commands")
    intent = NetworkIntent(
        command=args.command,
        check_only=bool(getattr(args, "check", False)),
        client_only=bool(getattr(args, "client_only", False)),
        uninstall=getattr(args, "action", None) == "uninstall",
        dry_run=bool(getattr(args, "dry_run", False)),
        json_output=bool(getattr(args, "json_output", False)),
    )
    try:
        profile = _load_standalone_profile(args.config.expanduser())
    except Exception as exc:
        if intent.json_output:
            emit(json.dumps(phase_result_dict(status="failed", message=str(exc), exit_code=1), ensure_ascii=False))
        else:
            print(f"tailscale_lanproxy.network_daemons: {exc}", file=sys.stderr, flush=True)
        return 1
    return _dispatch_intent(profile, intent, runner=runner, probe=probe, out=emit, sleep=sleep)


if __name__ == "__main__":
    raise SystemExit(main())
