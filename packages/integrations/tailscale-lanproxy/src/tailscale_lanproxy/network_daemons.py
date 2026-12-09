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
from typing import Any

from mpcore.fs import write_file_locked
from mpcore.launchd import (
    DEFAULT_DAEMON_DIR,
    LaunchdAdapter,
    PrivilegedStep,
    ServiceSpec,
    deferred_retired_for,
    plist_matches_spec,
    privileged_install_steps,
    privileged_uninstall_steps,
    render_runbook,
    retire_legacy_services,
    stage_system_plist,
)
from mpcore.paths import default_cache_dir_str, default_state_dir_str
from mpcore.plugin_manifest import build_wrapper_manifest
from mpcore.process import ProcessResult, responsible_pid, run_argv
from mpcore.reconcile import PlanAction, Reconciler, ResourceItem
from mpcore.resource import ResourceSpec, SnapshotLoader

RunnerFn = Callable[[Sequence[str]], ProcessResult]
ProbeFn = Callable[[int], bool]
_SUDO = "/usr/bin/sudo"
_MANAGED_MARKER = "macos-platform ssh_config.d"
_DEFAULT_AGENT_DIR = "~/Library/LaunchAgents"
_DEFAULT_STAGING_DIR = default_state_dir_str("launchd-daemons")
_HOST_DIR_ENVS = ("MACTRL_HOST_DIR", "MACOS_PLATFORM_HOST_DIR")
_HOST_DIR_ENV = _HOST_DIR_ENVS[0]
_HOST_SETTINGS_FILE = "host.yaml"
_CODECS = {".yaml": "yaml", ".yml": "yaml", ".json": "json", ".toml": "toml"}
_MAX_TREE_DEPTH = 64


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
    daemon_dir = _plist_dir_for(profile, spec)
    steps: list[PrivilegedStep] = []
    seen: set[str] = set()
    for legacy_label in _retired_labels_for(profile, spec.label):
        if legacy_label in seen:
            continue
        seen.add(legacy_label)
        legacy_plist = daemon_dir / f"{legacy_label}.plist"
        if legacy_plist.is_symlink() or legacy_plist.exists():
            legacy_spec = ServiceSpec(label=legacy_label, domain="system", program_arguments=["/usr/bin/true"])
            uninstall = privileged_uninstall_steps(legacy_spec, daemon_dir=str(daemon_dir))
            steps.append(uninstall[0])
            steps.append(PrivilegedStep(
                (_SUDO, "/bin/launchctl", "print", f"system/{legacy_label}"),
                f"wait until retired {legacy_label} has left system",
                repeat_until_failure=True,
            ))
            steps.extend(uninstall[1:])
    return steps


def _count_dependents_probe(runner: RunnerFn = run_argv) -> Callable[[str, int], int]:
    """Build a `LaunchdAdapter.dependents_probe` counting escaped dependents charged to an anchor PID."""

    def probe(_label: str, anchor_pid: int) -> int:
        result = runner(["/bin/ps", "-xo", "pid=,ppid=,comm="])
        if result.timed_out or result.returncode != 0:
            return 0
        table: dict[int, int] = {}
        for line in result.stdout.decode("utf-8", errors="replace").splitlines():
            parts = line.split(None, 2)
            if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
                table[int(parts[0])] = int(parts[1])
        inside: set[int] = set()
        for pid, ppid in table.items():
            if pid == anchor_pid:
                continue
            current = ppid
            for _ in range(_MAX_TREE_DEPTH):
                if current == anchor_pid:
                    inside.add(pid)
                    break
                if current in (0, 1) or current not in table:
                    break
                current = table[current]
        return sum(1 for pid in table if pid != anchor_pid and pid not in inside and responsible_pid(pid) == anchor_pid)

    return probe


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


def _host_dir_from_profile(profile: Any) -> Path | None:
    for env_name in _HOST_DIR_ENVS:
        override = (os.environ.get(env_name) or "").strip()
        if override:
            return Path(override).expanduser()
    machine = getattr(profile, "machine", None)
    explicit = getattr(machine, "host_dir", None)
    if explicit:
        return Path(explicit).expanduser()
    for attr in ("packages_dir", "shell_dir"):
        value = getattr(machine, attr, None)
        if value:
            return Path(value).expanduser().parent / "host"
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


def _declared_service(profile: Any, label: str) -> ServiceSpec:
    spec = _find_declared_service(profile, label)
    if spec is None:
        raise NetworkCommandError(f"the profile declares no service {label!r}")
    return spec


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


def tailscale_command(
    profile: Any,
    argv: Sequence[str],
    *,
    runner: RunnerFn = run_argv,
    probe: ProbeFn | None = None,
    out: Callable[[str], None] = lambda line: print(line, flush=True),
) -> int:
    """Reconcile the SSH client Include and check/print privileged tailscaled steps until current."""
    args = list(argv)
    dry_run = False
    check_only = False
    json_output = False
    for token in args:
        if token == "--dry-run":
            dry_run = True
        elif token == "--check":
            check_only = True
        elif token == "--json":
            json_output = True
        else:
            out("usage: tailscale-lanproxy tailscale [--check] [--dry-run] [--json]")
            return 2
    read_only = dry_run or check_only
    host, base = _network_host(profile)
    spec = _find_declared_service(profile, host.tailscaled_label)
    if spec is None or not _service_gate_allows(profile, spec.label):
        if check_only or json_output:
            reason = (
                f"{host.tailscaled_label} is disabled by module gate"
                if spec is not None
                else f"no {host.tailscaled_label} service declared in profile"
            )
            _emit_phase_result(
                {"status": "skipped", "message": reason, "actions": [], "warnings": [], "exit_code": 0},
                json_output=json_output,
                out=out,
            )
            return 0
        if spec is None:
            raise NetworkCommandError(f"the profile declares no service {host.tailscaled_label!r}")
    actions: list[str] = []
    warnings: list[str] = []
    changed_any = False
    if host.ssh is not None and host.ssh.include_glob:
        glob = str(_resolve_path(host.ssh.include_glob, base)) if base else host.ssh.include_glob
        changed = apply_ssh_include(
            _expand(host.ssh.config),
            glob,
            retired_markers=host.ssh.retired_markers,
            dry_run=read_only,
        )
        changed_any |= changed and not read_only
        verb = "would write" if (read_only and changed) else ("written" if changed else "already present")
        actions.append(f"SSH client Include {verb} in {host.ssh.config}")
    state = tailscaled_check(spec, runner=runner, probe=probe or port_reachable)
    installed = _plist_dir_for(profile, spec) / f"{spec.label}.plist"
    retire_steps = _retired_system_uninstall_steps(profile, spec)
    if plist_matches_spec(installed, spec) and state.loaded and state.listening and not retire_steps:
        actions.append(f"{spec.label} is current and its SOCKS5 port is listening")
        rc = 0
        message = ""
    elif dry_run:
        actions.append(f"would stage root install steps for {spec.label}")
        rc = 0
        message = ""
    elif check_only:
        actions.append(f"{spec.label} needs root to install or reload (run `mactrl tailscale`)")
        rc = 1
        message = f"{spec.label} is not current or SOCKS5 is not listening"
    else:
        retired_labels = _retired_labels_for(profile, spec.label)
        steps = [
            *retire_steps,
            *tailscaled_install_steps(
                spec,
                staging_dir=_expand(host.staging_dir),
                runner=runner,
                retired_labels=retired_labels,
            ),
        ]
        actions.append(f"{spec.label} needs root to install or reload; run:")
        actions.append(render_runbook(steps).rstrip("\n"))
        rc = 1
        message = f"{spec.label} needs root install or reload"
    if state.listening and not state.logged_in:
        if json_output:
            warnings.append("the tailnet is not logged in yet")
        actions.append("the tailnet is not logged in yet; run once:")
        actions.append(render_runbook([tailscaled_login_step(spec)]).rstrip("\n"))
    status = "failed" if rc != 0 else ("changed" if changed_any else "ok")
    _emit_phase_result(
        {"status": status, "message": message, "actions": actions, "warnings": warnings, "exit_code": rc},
        json_output=json_output,
        out=out,
    )
    return rc


def lanproxy_command(
    profile: Any,
    argv: Sequence[str],
    *,
    runner: RunnerFn = run_argv,
    probe: ProbeFn | None = None,
    out: Callable[[str], None] = lambda line: print(line, flush=True),
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Install, verify, or uninstall the user-domain lanproxy LaunchAgent."""
    uninstall = False
    dry_run = False
    json_output = False
    for token in argv:
        if token == "uninstall" and not uninstall:
            uninstall = True
        elif token == "--dry-run":
            dry_run = True
        elif token == "--json":
            json_output = True
        else:
            out("usage: tailscale-lanproxy lanproxy [uninstall] [--dry-run] [--json]")
            return 2
    host, _ = _network_host(profile)
    spec = _find_declared_service(profile, host.lanproxy_label)
    if spec is None:
        if json_output or dry_run:
            _emit_phase_result(
                {
                    "status": "skipped",
                    "message": f"no {host.lanproxy_label} service declared in profile",
                    "actions": [],
                    "warnings": [],
                    "exit_code": 0,
                },
                json_output=json_output,
                out=out,
            )
            return 0
        raise NetworkCommandError(f"the profile declares no service {host.lanproxy_label!r}")
    if not uninstall and not _service_gate_allows(profile, spec.label):
        _emit_phase_result(
            {
                "status": "skipped",
                "message": f"{spec.label} is disabled by module gate",
                "actions": [],
                "warnings": [],
                "exit_code": 0,
            },
            json_output=json_output,
            out=out,
        )
        return 0
    target = _plist_dir_for(profile, spec)
    anchors = [host.anchor_executable] if host.anchor_executable else []
    adapter = LaunchdAdapter(
        target,
        runner=runner,
        managed_labels=[spec.label],
        anchor_executables=anchors,
        dependents_probe=_count_dependents_probe(runner),
    )
    if uninstall:
        if not (target / f"{spec.label}.plist").exists() and not adapter.is_loaded(spec.label):
            _emit_phase_result(
                {"status": "ok", "message": "", "actions": [f"{spec.label} is not installed"], "warnings": [], "exit_code": 0},
                json_output=json_output,
                out=out,
            )
            return 0
        if dry_run:
            _emit_phase_result(
                {"status": "ok", "message": "", "actions": [f"would remove {spec.label}"], "warnings": [], "exit_code": 0},
                json_output=json_output,
                out=out,
            )
            return 0
        adapter.apply_action(PlanAction(op="remove", id=spec.label, reason="lanproxy uninstall"))
        _emit_phase_result(
            {"status": "changed", "message": "", "actions": [f"{spec.label} removed"], "warnings": [], "exit_code": 0},
            json_output=json_output,
            out=out,
        )
        return 0
    desired = spec.model_copy(update={"plist_dir": str(target)})
    retired_labels = _retired_labels_for(profile, spec.label)
    if dry_run:
        retired = retire_legacy_services(adapter, retired_labels, dry_run=True) if retired_labels else []
        plan = Reconciler().plan(adapter, [ResourceItem(id=spec.label, desired_state=desired)])
        dry_actions = [f"would retire legacy LaunchAgent {label}" for label in retired]
        dry_actions.append(f"would install or reload {spec.label}" if plan.has_changes else f"{spec.label} is current")
        _emit_phase_result(
            {"status": "ok", "message": "", "actions": dry_actions, "warnings": [], "exit_code": 0},
            json_output=json_output,
            out=out,
        )
        return 0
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
        _emit_phase_result(
            {"status": "failed", "message": msg, "actions": actions, "warnings": warnings, "exit_code": 1},
            json_output=json_output,
            out=out,
        )
        return 1
    check_port = probe or port_reachable
    socks = _flag(spec, "socks-port")
    if socks and socks.isdigit() and not check_port(int(socks)):
        warnings.append(f"SOCKS5 port {socks} is not listening; start the userspace tailscaled first or requests get 502")
    report = Reconciler().apply(adapter, [ResourceItem(id=spec.label, desired_state=desired)])
    if spec.label in adapter.deferred:
        msg = f"{spec.label}: new definition written; not reloaded while processes outside its anchor depend on it"
        _emit_phase_result(
            {"status": "failed", "message": msg, "actions": actions, "warnings": warnings, "exit_code": 1},
            json_output=json_output,
            out=out,
        )
        return 1
    if report.errors or not report.verified:
        msg = f"{spec.label} did not converge: {'; '.join(report.errors) or 'not running after reload'}"
        _emit_phase_result(
            {"status": "failed", "message": msg, "actions": actions, "warnings": warnings, "exit_code": 1},
            json_output=json_output,
            out=out,
        )
        return 1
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
        _emit_phase_result(
            {"status": "failed", "message": msg, "actions": actions, "warnings": warnings, "exit_code": 1},
            json_output=json_output,
            out=out,
        )
        return 1
    changed = bool(report.applied or retired)
    actions.append(f"{spec.label} {'installed' if report.applied else 'is current and running'} (127.0.0.1:{listen_port})")
    _emit_phase_result(
        {
            "status": "changed" if changed else "ok",
            "message": "",
            "actions": actions,
            "warnings": warnings,
            "exit_code": 0,
        },
        json_output=json_output,
        out=out,
    )
    return 0


def ssh_command(
    profile: Any,
    argv: Sequence[str],
    *,
    runner: RunnerFn = run_argv,
    probe: ProbeFn | None = None,
    out: Callable[[str], None] = lambda line: print(line, flush=True),
) -> int:
    """Reconcile ~/.ssh/config Include and check/print privileged steps for socket-activated sshd."""
    dry_run = False
    check_only = False
    client_only = False
    json_output = False
    for token in argv:
        if token == "--dry-run":
            dry_run = True
        elif token == "--check":
            check_only = True
        elif token == "--client-only":
            client_only = True
        elif token == "--json":
            json_output = True
        else:
            out("usage: tailscale-lanproxy ssh [--check] [--client-only] [--dry-run] [--json]")
            return 2
    read_only = dry_run or check_only
    host, base = _network_host(profile)
    actions: list[str] = []
    changed_any = False
    if host.ssh is not None and host.ssh.include_glob:
        glob = str(_resolve_path(host.ssh.include_glob, base)) if base else host.ssh.include_glob
        changed = apply_ssh_include(
            _expand(host.ssh.config),
            glob,
            retired_markers=host.ssh.retired_markers,
            dry_run=read_only,
        )
        changed_any |= changed and not read_only
        verb = "would write" if (read_only and changed) else ("written" if changed else "already present")
        actions.append(f"SSH client Include {verb} in {host.ssh.config}")
    spec = _find_declared_service(profile, host.sshd_label)
    if client_only:
        # Sync step: reconcile only the client Include. A sshd that needs root is reported by the separate
        # read-only `ssh --check` probe (S-57), so this path never returns the root runbook as a failure.
        if not actions:
            _emit_phase_result(
                {"status": "skipped", "message": "SSH client Include is not configured", "actions": [], "warnings": [], "exit_code": 0},
                json_output=json_output,
                out=out,
            )
            return 0
        _emit_phase_result(
            {"status": "changed" if changed_any else "ok", "message": "", "actions": actions, "warnings": [], "exit_code": 0},
            json_output=json_output,
            out=out,
        )
        return 0
    if spec is not None and not _service_gate_allows(profile, spec.label):
        spec = None
    if spec is None:
        if not actions:
            _emit_phase_result(
                {"status": "skipped", "message": "SSH client Include and sshd are not configured", "actions": [], "warnings": [], "exit_code": 0},
                json_output=json_output,
                out=out,
            )
            return 0
        _emit_phase_result(
            {"status": "changed" if changed_any else "ok", "message": "", "actions": actions, "warnings": [], "exit_code": 0},
            json_output=json_output,
            out=out,
        )
        return 0
    state = sshd_check(spec, runner=runner, probe=probe or port_reachable)
    installed = _plist_dir_for(profile, spec) / f"{spec.label}.plist"
    retire_steps = _retired_system_uninstall_steps(profile, spec)
    if plist_matches_spec(installed, spec) and state.loaded and state.listening and not retire_steps:
        actions.append(f"{spec.label} is current and listening")
        _emit_phase_result(
            {"status": "changed" if changed_any else "ok", "message": "", "actions": actions, "warnings": [], "exit_code": 0},
            json_output=json_output,
            out=out,
        )
        return 0
    if dry_run:
        actions.append(f"would stage root install steps for {spec.label}")
        _emit_phase_result(
            {"status": "ok", "message": "", "actions": actions, "warnings": [], "exit_code": 0},
            json_output=json_output,
            out=out,
        )
        return 0
    if check_only:
        actions.append(f"{spec.label} needs root to install or reload (run `mactrl ssh`)")
        _emit_phase_result(
            {
                "status": "failed",
                "message": f"{spec.label} is not current or listening",
                "actions": actions,
                "warnings": [],
                "exit_code": 1,
            },
            json_output=json_output,
            out=out,
        )
        return 1
    steps = [*retire_steps, *sshd_install_steps(spec, staging_dir=_expand(host.staging_dir))]
    actions.append(f"{spec.label} needs root to install or reload; run:")
    actions.append(render_runbook(steps).rstrip("\n"))
    _emit_phase_result(
        {
            "status": "failed",
            "message": f"{spec.label} needs root install or reload",
            "actions": actions,
            "warnings": [],
            "exit_code": 1,
        },
        json_output=json_output,
        out=out,
    )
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
    try:
        if name == "tailscale":
            return tailscale_command(profile, argv, runner=run, probe=probe, out=emit)
        if name == "lanproxy":
            return lanproxy_command(profile, argv, runner=run, probe=probe, out=emit, sleep=sleep)
        if name == "ssh":
            return ssh_command(profile, argv, runner=run, probe=probe, out=emit)
    except (NetworkCommandError, ModuleNotFoundError, FileNotFoundError, ValueError) as exc:
        if "--json" in argv:
            emit(json.dumps({"status": "failed", "message": str(exc), "actions": [], "warnings": [], "exit_code": 1}, ensure_ascii=False))
        else:
            print(f"mactrl {name}: {exc}", file=sys.stderr, flush=True)
        return 1
    emit(f"tailscale_lanproxy.network_daemons does not handle {name!r}; known: lanproxy, ssh, tailscale")
    return 2


_MANIFEST_COMMANDS: tuple[dict[str, Any], ...] = (
    {
        "name": "tailscale",
        "entrypoint": "tailscale_lanproxy.network_daemons:main",
        "usage": "tailscale-lanproxy --config CONFIG tailscale [--check] [--dry-run] [--json]",
    },
    {
        "name": "lanproxy",
        "entrypoint": "tailscale_lanproxy.network_daemons:main",
        "usage": "tailscale-lanproxy --config CONFIG lanproxy [uninstall] [--dry-run] [--json]",
    },
    {
        "name": "ssh",
        "entrypoint": "tailscale_lanproxy.network_daemons:main",
        "usage": "tailscale-lanproxy --config CONFIG ssh [--check] [--client-only] [--dry-run] [--json]",
    },
)

_MANIFEST_PHASES: tuple[dict[str, Any], ...] = (
    {
        "name": "tailscale",
        "entrypoint": "tailscale_lanproxy.network_daemons:tailscale_command",
        "kind": "probe",
        "title": "Userspace tailscaled SOCKS5 daemon",
        "description": "Userspace tailscaled SOCKS5 daemon and SSH Include",
        "argv": ["tailscale-lanproxy", "--config", "{profile}", "tailscale", "--check"],
        "when_installed": "tailscale-lanproxy",
        "after": ["tmux", "vpnbox-check"],
        "before": ["model-drift", "host"],
        "dry_run_args": ["--dry-run"],
        "json_args": ["--json"],
    },
    {
        "name": "lanproxy",
        "entrypoint": "tailscale_lanproxy.network_daemons:lanproxy_command",
        "kind": "step",
        "title": "Loopback LANProxy SOCKS5 forwarder",
        "description": "Loopback subdomain HTTP/WebSocket SOCKS5 forwarder agent",
        "argv": ["tailscale-lanproxy", "--config", "{profile}", "lanproxy"],
        "when_installed": "tailscale-lanproxy",
        "after": ["host", "tmux", "tailscale", "rime"],
        "before": ["services", "restart-stale"],
        "dry_run_args": ["--dry-run"],
        "json_args": ["--json"],
    },
    {
        "name": "ssh",
        "entrypoint": "tailscale_lanproxy.network_daemons:ssh_command",
        "kind": "step",
        "title": "SSH client Include",
        "description": "Managed ~/.ssh/config Include block; retired blocks are replaced",
        "argv": ["tailscale-lanproxy", "--config", "{profile}", "ssh", "--client-only"],
        "when_installed": "tailscale-lanproxy",
        "after": ["tmux", "tailscale"],
        "before": ["model-drift", "host", "ssh-sshd"],
        "dry_run_args": ["--dry-run"],
        "json_args": ["--json"],
    },
    {
        "name": "ssh-sshd",
        "entrypoint": "tailscale_lanproxy.network_daemons:ssh_command",
        "kind": "probe",
        "title": "Socket-activated sshd check",
        "description": "sshd root install or reload runbook; read-only and never runs sudo",
        "argv": ["tailscale-lanproxy", "--config", "{profile}", "ssh", "--check"],
        "when_installed": "tailscale-lanproxy",
        "after": ["ssh"],
        "before": ["model-drift", "host"],
        "dry_run_args": ["--dry-run"],
        "json_args": ["--json"],
    },
)

_MANIFEST_EXTRA: dict[str, Any] = {
    "launch_agents": [
        {
            "label": "org.macos-platform.lanproxy",
            "domain": "gui",
            "module": "tailscale_lanproxy.socks_forward",
        }
    ],
    "launch_daemons": [
        {
            "label": "org.macos-platform.tailscaled",
            "domain": "system",
        },
        {
            "label": "org.macos-platform.sshd",
            "domain": "system",
        },
    ],
}


_MANIFEST_REQUIRES: dict[str, list[str]] = {
    "brew_formulae": ["tailscale"],
    "python": ["tailscale-lanproxy>=0.1.0"],
}

_MANIFEST_WRAPPER_COMMANDS: dict[str, dict[str, Any]] = {
    "ssh": {
        "argv": ["tailscale-lanproxy", "--config", "{profile}", "ssh"],
        "when_installed": "tailscale-lanproxy",
        "description": "SSH client Include block and socket-activated sshd",
    },
    "tailscale": {
        "argv": ["tailscale-lanproxy", "--config", "{profile}", "tailscale"],
        "when_installed": "tailscale-lanproxy",
        "description": "Userspace tailscaled SOCKS5 daemon and SSH Include",
    },
    "lanproxy": {
        "argv": ["tailscale-lanproxy", "--config", "{profile}", "lanproxy"],
        "when_installed": "tailscale-lanproxy",
        "description": "Loopback subdomain HTTP/WebSocket SOCKS5 forwarder agent",
    },
}

_MANIFEST_SPEC: dict[str, Any] = {
    "name": "network-daemons",
    "package": "tailscale_lanproxy.network_daemons",
    "description": "Userspace tailscaled SOCKS5 daemon, loopback LANProxy forwarder, and SSH client/sshd helpers.",
    "binary": "tailscale-lanproxy",
    "module": "tailscale_lanproxy.network_daemons",
    "cli_commands": _MANIFEST_COMMANDS,
    "phases": _MANIFEST_PHASES,
    "wrapper_commands": _MANIFEST_WRAPPER_COMMANDS,
    "requires": _MANIFEST_REQUIRES,
}


def wrapper_manifest() -> dict[str, Any]:
    """Return Tailscale & LANProxy's declarative standalone wrapper manifest (pure data, no I/O)."""
    return build_wrapper_manifest(
        **_MANIFEST_SPEC,
        extra={
            "launch_agents": [dict(item) for item in _MANIFEST_EXTRA["launch_agents"]],
            "launch_daemons": [dict(item) for item in _MANIFEST_EXTRA["launch_daemons"]],
        },
    )


_TEMPLATE_VAR_RE = re.compile(r"\{(home|profile_dir|state_dir|cache_dir|local_bin|brew_prefix|host_dir)\}")


def _default_brew_prefix() -> str:
    return "/opt/homebrew" if Path("/opt/homebrew").is_dir() else "/usr/local"


def _expand_templates(value: Any, variables: Mapping[str, str]) -> Any:
    """Recursively expand known `{name}` placeholders across strings, lists, and dicts."""
    from mpcore.plugin_manifest import expand_templates

    return expand_templates(value, variables, pattern=_TEMPLATE_VAR_RE)


@dataclass(frozen=True)
class _StandaloneMachine:
    host_dir: str | None = None
    packages_dir: str | None = None
    shell_dir: str | None = None


@dataclass(frozen=True)
class _StandaloneProfile:
    services: list[ServiceSpec]
    host: dict[str, Any]
    state_dir: str = default_state_dir_str()
    cache_dir: str = default_cache_dir_str()
    machine: _StandaloneMachine | None = None
    enabled_modules: tuple[str, ...] = ()
    service_modules: Mapping[str, str] = field(default_factory=dict)
    service_retired_labels: Mapping[str, list[str]] = field(default_factory=dict)


def _resolve_standalone_host_dir(raw: Mapping[str, Any], profile_dir: Path) -> Path | None:
    override = os.environ.get(_HOST_DIR_ENV)
    if override:
        return Path(override).expanduser().resolve()
    machine = raw.get("machine") if isinstance(raw.get("machine"), Mapping) else {}
    explicit = machine.get("host_dir")
    if explicit:
        path = Path(str(explicit)).expanduser()
        return path.resolve() if path.is_absolute() else (profile_dir / path).resolve()
    for key in ("packages_dir", "shell_dir"):
        val = machine.get(key)
        if val:
            path = Path(str(val)).expanduser()
            anchored = path.resolve() if path.is_absolute() else (profile_dir / path).resolve()
            return anchored.parent / "host"
    return None


def _load_standalone_profile(config_path: Path) -> _StandaloneProfile:
    from mpcore.plugin_manifest import load_service_profile_yaml

    resolved_cfg = config_path.expanduser().resolve()
    profile_dir = resolved_cfg.parent
    raw = _load_raw_mapping(resolved_cfg)
    raw_services = raw.get("services")
    if raw_services is not None and not isinstance(raw_services, list):
        raise ValueError("config 'services' must be a list of launchd service definitions")

    home = Path.home()
    base_vars: dict[str, str] = {
        "home": str(home),
        "profile_dir": str(profile_dir),
        "local_bin": str(home / ".local" / "bin"),
        "brew_prefix": _default_brew_prefix(),
    }
    state_raw = _expand_templates(str(raw.get("state_dir") or default_state_dir_str()), base_vars)
    cache_raw = _expand_templates(str(raw.get("cache_dir") or default_cache_dir_str()), base_vars)
    state_dir = str(Path(state_raw).expanduser())
    cache_dir = str(Path(cache_raw).expanduser())
    host_dir_path = _resolve_standalone_host_dir(raw, profile_dir)
    variables: dict[str, str] = {
        **base_vars,
        "state_dir": state_dir,
        "cache_dir": cache_dir,
    }
    if host_dir_path is not None:
        variables["host_dir"] = str(host_dir_path)

    # Delegate service loading to mpcore's shared v2 profile loader when YAML/JSON so slimmed v2
    # profiles merge plugin-owned services (e.g. org.macos-platform.lanproxy from mactrl-plugin.yaml).
    merged_profile = (
        load_service_profile_yaml(resolved_cfg)
        if resolved_cfg.suffix.lower() in (".yaml", ".yml", ".json")
        else None
    )
    if merged_profile is not None:
        services = list(getattr(merged_profile, "services", ()) or ())
        if not services and raw_services:
            services = [ServiceSpec.model_validate(item) for item in _expand_templates(raw_services, variables)]
        enabled_modules = tuple(str(m) for m in (getattr(merged_profile, "enabled_modules", ()) or ()))
        service_modules = {str(k): str(v) for k, v in (getattr(merged_profile, "service_modules", None) or {}).items()}
        service_retired_labels = {
            str(k): [str(v) for v in vals if str(v).strip()]
            for k, vals in (getattr(merged_profile, "service_retired_labels", None) or {}).items()
            if isinstance(vals, Sequence) and not isinstance(vals, (str, bytes))
        }
    else:
        expanded_services = _expand_templates(raw_services or [], variables)
        services = [ServiceSpec.model_validate(item) for item in expanded_services]
        enabled_modules = tuple(str(m) for m in (raw.get("enabled_modules") or ()))
        raw_gates = raw.get("service_modules") if isinstance(raw.get("service_modules"), Mapping) else {}
        service_modules = {str(k): str(v) for k, v in raw_gates.items()}
        raw_retired = raw.get("service_retired_labels") if isinstance(raw.get("service_retired_labels"), Mapping) else {}
        service_retired_labels = {
            str(k): [str(v) for v in vals if str(v).strip()]
            for k, vals in raw_retired.items()
            if isinstance(vals, Sequence) and not isinstance(vals, (str, bytes))
        }

    if isinstance(raw.get("host"), Mapping):
        host_raw: Mapping[str, Any] = raw["host"]
    elif host_dir_path is not None and (host_dir_path / _HOST_SETTINGS_FILE).is_file():
        host_raw = _load_raw_mapping(host_dir_path / _HOST_SETTINGS_FILE)
    else:
        host_raw = raw
    expanded_host = _expand_templates(dict(host_raw), variables)

    machine_raw = raw.get("machine") if isinstance(raw.get("machine"), Mapping) else {}
    machine = _StandaloneMachine(
        host_dir=str(host_dir_path) if host_dir_path is not None else None,
        packages_dir=str(machine_raw["packages_dir"]) if machine_raw.get("packages_dir") else None,
        shell_dir=str(machine_raw["shell_dir"]) if machine_raw.get("shell_dir") else None,
    ) if (host_dir_path is not None or machine_raw) else None
    return _StandaloneProfile(
        services=services,
        host=expanded_host,
        state_dir=state_dir,
        cache_dir=cache_dir,
        machine=machine,
        enabled_modules=enabled_modules,
        service_modules=service_modules,
        service_retired_labels=service_retired_labels,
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
    ts_p = sub.add_parser("tailscale", help="Reconcile SSH Include and check/print tailscaled root steps.")
    ts_p.add_argument("--check", action="store_true", help="Read-only check without writing ~/.ssh/config or staging plists.")
    ts_p.add_argument("--dry-run", action="store_true", help="Report planned tailscale changes without writing.")
    ts_p.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON output.")

    lp = sub.add_parser("lanproxy", help="Install, verify, or uninstall the lanproxy LaunchAgent.")
    lp.add_argument("action", nargs="?", choices=("uninstall",), default=None)
    lp.add_argument("--dry-run", action="store_true", help="Report planned lanproxy changes without modifying launchd.")
    lp.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON output.")

    ssh_p = sub.add_parser("ssh", help="Reconcile SSH client Include and check/print sshd root steps.")
    ssh_p.add_argument("--check", action="store_true", help="Read-only check without writing ~/.ssh/config or staging plists.")
    ssh_p.add_argument("--client-only", action="store_true",
                       help="Reconcile only the SSH client Include; never report the sshd root runbook.")
    ssh_p.add_argument("--dry-run", action="store_true", help="Report planned SSH changes without writing.")
    ssh_p.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON output.")

    args = parser.parse_args(list(argv) if argv is not None else sys.argv[1:])
    emit = out or (lambda line: print(line, flush=True))
    if args.wrapper_manifest:
        emit(json.dumps(wrapper_manifest(), ensure_ascii=False, indent=2))
        return 0
    if args.command is None:
        parser.error("a subcommand is required (or pass --wrapper-manifest)")
    if args.config is None:
        parser.error("--config PATH is required for network daemon commands")
    json_output = bool(getattr(args, "json_output", False))
    try:
        profile = _load_standalone_profile(args.config.expanduser())
    except Exception as exc:
        if json_output:
            emit(json.dumps({"status": "failed", "message": str(exc), "actions": [], "warnings": [], "exit_code": 1}, ensure_ascii=False))
        else:
            print(f"tailscale_lanproxy.network_daemons: {exc}", file=sys.stderr, flush=True)
        return 1
    if args.command == "tailscale":
        sub_argv: list[str] = []
        if args.check:
            sub_argv.append("--check")
        if args.dry_run:
            sub_argv.append("--dry-run")
        if args.json_output:
            sub_argv.append("--json")
        return network_macctl_command(profile, "tailscale", sub_argv, runner=runner, probe=probe, out=emit, sleep=sleep)
    if args.command == "lanproxy":
        sub_argv = ["uninstall"] if args.action == "uninstall" else []
        if args.dry_run:
            sub_argv.append("--dry-run")
        if args.json_output:
            sub_argv.append("--json")
        return network_macctl_command(profile, "lanproxy", sub_argv, runner=runner, probe=probe, out=emit, sleep=sleep)
    if args.command == "ssh":
        sub_argv = []
        if args.check:
            sub_argv.append("--check")
        if args.client_only:
            sub_argv.append("--client-only")
        if args.dry_run:
            sub_argv.append("--dry-run")
        if args.json_output:
            sub_argv.append("--json")
        return network_macctl_command(profile, "ssh", sub_argv, runner=runner, probe=probe, out=emit, sleep=sleep)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
