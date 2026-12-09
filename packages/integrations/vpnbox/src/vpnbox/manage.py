"""User-side vpnbox management: read-only check, privileged runbook steps, image build, control client.

Nothing here needs or runs sudo. Root work (staging the daemon, loading the
LaunchDaemon, keychain items, residue cleanup) is returned as explicit steps for
the operator; `check` only reads files, `launchctl print`, the socket table,
keychain presence and the container engine, and never connects to a hijacked
address (that dials).
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator, Sequence
import contextlib
from contextlib import contextmanager
from dataclasses import dataclass, field
import getpass
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import sys
import tempfile
from typing import Any

from mpcore.fs import sha256_hex
from mpcore.launchd import (
    PrivilegedStep,
    ServiceSpec,
    plist_matches_spec,
    privileged_install_steps,
    privileged_uninstall_steps,
    render_runbook,
    stage_system_plist,
)
from mpcore.paths import plugin_state_dir
from mpcore.process import ProcessResult, run_argv

from vpnbox.daemon import CTRL_PORT, KEYCHAIN, load_profiles

RunnerFn = Callable[[Sequence[str]], ProcessResult]
PACKAGE_DIR = Path(__file__).resolve().parent
IMAGE_DIR = PACKAGE_DIR / "image"
DAEMON_FILES = ("daemon.py", "forward.py")
IMAGE_INPUTS = ("Dockerfile", "entrypoint.sh", "health.sh")
IMAGE_INPUTS_LABEL = "org.macos-platform.inputs"
STAGED_PROFILES = "profiles.conf"
_LEGACY_DAEMON_PATTERN = r"libexec/vpnbox/vpnboxd\.py"
_SUDO = "/usr/bin/sudo"
_ALIAS_RE = re.compile(r"^\s*inet (\d+\.\d+\.\d+\.\d+) ", re.MULTILINE)
_SCUTIL_KEY_RE = re.compile(r"= (State:/Network/Service/vpnbox-[A-Za-z0-9_.-]+/DNS)")
_HOSTS_MARK_RE = re.compile(r"# >>> vpnbox\b")
_HOSTS_SED_BEGIN = "# >>> vpnbox"
_HOSTS_SED_END = "# <<< vpnbox"
_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_IPV4_COLON_PORT_RE = re.compile(r"^(?:\*|\d+\.\d+\.\d+\.\d+):\d+$")
_IPV6_DOT_PORT_RE = re.compile(r"^(.+)\.(\d+)$")
_TESTNET_PREFIXES = ("192.0.2.", "198.51.100.", "203.0.113.", "127.")


def staged_dir(spec: ServiceSpec) -> Path:
    """Root-owned directory holding the daemon copy, derived from the declared ProgramArguments."""
    if spec.domain != "system" or len(spec.program_arguments) < 3:
        raise ValueError("the vpnbox spec must be a system daemon: python, daemon.py, profiles file")
    return Path(spec.program_arguments[1]).parent


def _inputs_digest() -> str:
    return sha256_hex(b"".join((IMAGE_DIR / name).read_bytes() for name in IMAGE_INPUTS))


@dataclass(frozen=True)
class TunnelProfile:
    """What a status reader needs per profile: the tunnel container and the address that triggers a dial."""

    name: str
    container: str
    poke_host: str
    poke_port: int


def tunnel_profiles(profiles_file: Path | str) -> dict[str, TunnelProfile]:
    """Load the declared profiles with the daemon's own parser (same collision rules) for status readers.

    The poke address is the hijack alias and port of each profile's first forward.
    """
    tunnels: dict[str, TunnelProfile] = {}
    for profile in load_profiles(str(profiles_file)):
        if not profile.fwds:
            continue
        host, port, _ = profile.fwds[0]
        tunnels[profile.name] = TunnelProfile(profile.name, profile.container, profile.aliases[host], int(port))
    return tunnels


def ctrl_dial(profile: str, *, port: int = CTRL_PORT, connect_timeout: float = 1.5, timeout: float = 6.0) -> str | None:
    """Send `dial <profile>` to the control port; return the reply line, or None when unreachable."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=connect_timeout) as conn:
            conn.settimeout(timeout)
            conn.sendall(f"dial {profile}\n".encode())
            data = b""
            while not data.endswith(b"\n"):
                chunk = conn.recv(512)
                if not chunk:
                    break
                data += chunk
    except OSError:
        return None
    return data.decode("utf-8", "replace").strip() or None


def _normalize_endpoint(endpoint: str) -> str:
    """Normalize a netstat/nettop endpoint (`host:port` or `host.port`) to `host:port`."""
    endpoint = endpoint.strip()
    if _IPV4_COLON_PORT_RE.fullmatch(endpoint):
        return endpoint
    dot = _IPV6_DOT_PORT_RE.fullmatch(endpoint)
    if dot is not None:
        return f"{dot.group(1)}:{dot.group(2)}"
    return endpoint


def listening_addresses(runner: RunnerFn = run_argv) -> set[str]:
    """`ip:port` pairs in LISTEN state from netstat and nettop (no connection is made)."""
    found: set[str] = set()
    netstat = runner(["/usr/sbin/netstat", "-anv", "-p", "tcp"])
    for line in netstat.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) > 5 and parts[0].startswith("tcp") and parts[5] == "LISTEN":
            found.add(_normalize_endpoint(parts[3]))
    nettop = runner(["/usr/bin/nettop", "-L", "1", "-m", "tcp", "-n"])
    for line in nettop.stdout.decode("utf-8", "replace").splitlines():
        fields = line.split(",")
        if len(fields) > 3 and fields[3] == "Listen":
            endpoint = re.sub(r"^tcp[46] ", "", fields[1]).split("<->", 1)[0]
            found.add(_normalize_endpoint(endpoint))
    return found


@dataclass
class VpnboxCheck:
    """Read-only state; `current` only when every installed piece matches the packaged source."""

    installed: bool = False
    staged_current: bool = False
    plist_current: bool = False
    credentials_present: bool = False
    loaded: bool = False
    hijack_listening: bool = False
    control_listening: bool = False
    image: str = "unknown"  # current | stale | missing | unknown
    notes: list[str] = field(default_factory=list)

    @property
    def current(self) -> bool:
        return (self.installed and self.staged_current and self.plist_current and self.credentials_present
                and self.loaded and self.hijack_listening and self.image == "current")


def image_state(image: str, *, docker: Sequence[str], runner: RunnerFn = run_argv) -> str:
    """current / stale / missing / unknown (engine unreachable) for the vpnbox image."""
    if runner([*docker, "info"]).returncode != 0:
        return "unknown"
    label = runner([*docker, "image", "inspect", "-f", f'{{{{index .Config.Labels "{IMAGE_INPUTS_LABEL}"}}}}', image])
    if label.returncode != 0:
        return "missing"
    return "current" if label.stdout.decode().strip() == _inputs_digest() else "stale"


def check(
    spec: ServiceSpec,
    *,
    profiles_file: Path,
    image: str = "macos-platform-vpnbox",
    docker: Sequence[str] = ("docker",),
    daemon_dir: Path = Path("/Library/LaunchDaemons"),
    runner: RunnerFn = run_argv,
) -> VpnboxCheck:
    """Compare installed pieces with the packaged source and observe the daemon without side effects."""
    state = VpnboxCheck()
    staged = staged_dir(spec)
    installed_plist = daemon_dir / f"{spec.label}.plist"
    state.installed = installed_plist.is_file()
    state.plist_current = plist_matches_spec(installed_plist, spec)
    pairs = [(PACKAGE_DIR / name, staged / name) for name in DAEMON_FILES] + [(profiles_file, staged / STAGED_PROFILES)]
    state.staged_current = all(dest.is_file() and dest.read_bytes() == src.read_bytes() for src, dest in pairs)
    staged_profiles = staged / STAGED_PROFILES
    if profiles_file.is_file():
        if not staged_profiles.is_file():
            state.notes.append(
                f"staged {staged_profiles} is missing; run `vpnbox --profiles {profiles_file} install` to stage"
            )
        elif staged_profiles.read_bytes() != profiles_file.read_bytes():
            state.notes.append(
                f"{profiles_file} differs from staged {staged_profiles}; "
                f"run `vpnbox --profiles {profiles_file} install` to sync"
            )
    state.loaded = runner(["/bin/launchctl", "print", f"system/{spec.label}"]).returncode == 0
    profiles = load_profiles(str(profiles_file))
    missing_creds = missing_credential_profiles([p.name for p in profiles], runner=runner)
    state.credentials_present = bool(profiles) and not missing_creds
    if missing_creds:
        state.notes.append(f"missing System keychain credentials for: {', '.join(missing_creds)}")
    listening = listening_addresses(runner)
    if profiles and profiles[0].fwds:
        host, port, _ = profiles[0].fwds[0]
        state.hijack_listening = f"{profiles[0].aliases[host]}:{port}" in listening
    state.control_listening = f"127.0.0.1:{CTRL_PORT}" in listening
    if not state.control_listening:
        state.notes.append("control port is not listening; forced redial from the control panel is unavailable")
    state.image = image_state(image, docker=docker, runner=runner)
    return state


def _validate_profile_name(name: str) -> str:
    if not _PROFILE_NAME_RE.fullmatch(name):
        raise ValueError(f"invalid vpnbox profile name: {name!r}")
    return name


def _security_interactive_quote(value: str) -> str:
    """Quote an argument for `security -i` (rejects control bytes and newlines)."""
    if not value or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValueError("keychain argument must be non-empty without control characters")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def set_credential(
    profile_name: str,
    account: str,
    password: str,
    *,
    keychain: str = KEYCHAIN,
    runner: Callable[..., ProcessResult] = run_argv,
) -> None:
    """Store `vpnbox-<profile_name>` in the System keychain via `security -i` stdin (secret never in argv)."""
    name = _validate_profile_name(profile_name)
    if not account or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in account):
        raise ValueError("account must be non-empty without control characters")
    if not password or any(ch in "\r\n\x00" for ch in password):
        raise ValueError("password must be non-empty and single-line without NUL bytes")
    item = f"vpnbox-{name}"
    script = (
        f"add-generic-password -U -s {_security_interactive_quote(item)} "
        f"-a {_security_interactive_quote(account)} "
        f"-w {_security_interactive_quote(password)} "
        f"-T /usr/bin/security {_security_interactive_quote(keychain)}\n"
    )
    result = runner(["/usr/bin/security", "-i"], input_bytes=script.encode("utf-8"), max_output_bytes=4096)
    if result.timed_out or result.returncode != 0:
        raise RuntimeError(f"storing System keychain item {item} failed (exit {result.returncode})")


def _default_python_bin() -> str:
    return str(Path.home() / ".local" / "bin" / "python3")


def missing_credential_profiles(
    profile_names: Sequence[str],
    *,
    keychain: str = KEYCHAIN,
    runner: RunnerFn = run_argv,
) -> list[str]:
    """Return profile names whose ``vpnbox-<name>`` item is absent from System.keychain."""
    missing: list[str] = []
    for name in profile_names:
        valid = _validate_profile_name(name)
        res = runner(["/usr/bin/security", "find-generic-password", "-s", f"vpnbox-{valid}", keychain])
        if res.timed_out or res.returncode != 0:
            missing.append(valid)
    return missing


def credential_steps(
    profile_names: Sequence[str],
    *,
    account: str = "<account>",
    python_bin: str | None = None,
    pythonpath: str | None = None,
) -> list[PrivilegedStep]:
    """Root steps storing each profile's credentials in System.keychain via the interactive stdin helper."""
    resolved_python = python_bin or _default_python_bin()
    steps: list[PrivilegedStep] = []
    for name in profile_names:
        valid = _validate_profile_name(name)
        item = f"vpnbox-{valid}"
        if pythonpath:
            argv: tuple[str, ...] = (
                _SUDO, "/usr/bin/env", f"PYTHONPATH={pythonpath}", resolved_python, "-m",
                "vpnbox.manage", "set-credential", valid, "--account", account,
            )
        else:
            argv = (
                _SUDO, resolved_python, "-m", "vpnbox.manage",
                "set-credential", valid, "--account", account,
            )
        steps.append(PrivilegedStep(
            argv,
            f"store credentials for profile {valid} in {KEYCHAIN} (prompts on /dev/tty; secret never in argv)",
        ))
        steps.append(PrivilegedStep((_SUDO, "/usr/bin/security", "find-generic-password", "-s", item, KEYCHAIN),
                                    f"verify the {item} item is in the System keychain"))
    return steps


def _retired_daemon_steps(
    retired_labels: Sequence[str],
    *,
    current_label: str,
    daemon_dir: Path,
    runner: RunnerFn = run_argv,
) -> list[PrivilegedStep]:
    """Root steps booting out and removing any present/loaded retired legacy system LaunchDaemons."""
    steps: list[PrivilegedStep] = []
    seen: set[str] = set()
    for raw in retired_labels:
        legacy_label = str(raw).strip()
        if not legacy_label or legacy_label == current_label or legacy_label in seen:
            continue
        seen.add(legacy_label)
        plist = daemon_dir / f"{legacy_label}.plist"
        present = plist.is_symlink() or plist.exists()
        loaded = runner(["/bin/launchctl", "print", f"system/{legacy_label}"]).returncode == 0
        if not present and not loaded:
            continue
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


def _retired_labels_from_profile(label: str, profile_path: str | None = None) -> tuple[str, ...]:
    """Read `service_retired_labels[label]` from the active MaCtrl profile, if available."""
    from mpcore.plugin_manifest import load_service_profile_yaml

    try:
        profile = load_service_profile_yaml(profile_path)
    except Exception:
        return ()
    if profile is None:
        return ()
    mapping = getattr(profile, "service_retired_labels", None) or {}
    raw = mapping.get(label, ())
    return tuple(str(item).strip() for item in raw if str(item).strip())


def install_steps(
    spec: ServiceSpec,
    *,
    profiles_file: Path,
    staging_dir: Path,
    retired_labels: Sequence[str] = (),
    daemon_dir: Path | str = "/Library/LaunchDaemons",
    hosts_file: Path = Path("/etc/hosts"),
    docker: Sequence[str] = ("docker",),
    runner: RunnerFn = run_argv,
    include_residue: bool = True,
) -> list[PrivilegedStep]:
    """Root steps: retire legacy daemons, clean residue, stage daemon/profiles, reset logs, kill strays, load."""
    staged = staged_dir(spec)
    plist = stage_system_plist(spec, staging_dir)
    steps = _retired_daemon_steps(
        retired_labels, current_label=spec.label, daemon_dir=Path(daemon_dir), runner=runner,
    )
    if include_residue:
        steps.extend(residue_steps(profiles_file=profiles_file, hosts_file=hosts_file, docker=docker, runner=runner))
    steps.append(PrivilegedStep((_SUDO, "/bin/mkdir", "-p", str(staged)), f"create {staged}"))
    for name in DAEMON_FILES:
        steps.append(PrivilegedStep((_SUDO, "/usr/bin/install", "-m", "755", "-o", "root", "-g", "wheel",
                                     str(PACKAGE_DIR / name), str(staged / name)), f"stage {name} root-owned"))
    steps.append(PrivilegedStep((_SUDO, "/usr/bin/install", "-m", "644", "-o", "root", "-g", "wheel",
                                 str(profiles_file), str(staged / STAGED_PROFILES)), "stage the profiles root-owned"))
    log_targets = [path for path in (spec.stdout_path, spec.stderr_path) if path]
    if log_targets:
        trunc = " && ".join(f": > {shlex.quote(path)}" for path in dict.fromkeys(log_targets))
        steps.append(PrivilegedStep((_SUDO, "/bin/sh", "-c", trunc),
                                    f"truncate daemon logs ({', '.join(dict.fromkeys(log_targets))})",
                                    allow_failure=True))
    daemon_steps = privileged_install_steps(spec, plist, daemon_dir=str(daemon_dir))
    daemon_script = str(staged / "daemon.py")
    current_pattern = "".join(f"\\{ch}" if ch in r".^$*+?()[]{}|\\" else ch for ch in daemon_script)
    loaded_match = re.search(
        r"^\s*pid = (\d+)",
        runner(["/bin/launchctl", "print", f"system/{spec.label}"]).stdout.decode("utf-8", "replace"),
        re.M,
    )
    loaded_pid = loaded_match.group(1) if loaded_match else None
    stuck_entries: list[tuple[str, str]] = []
    seen_pids: set[str] = set()
    for desc, pat in ((daemon_script, current_pattern), ("legacy vpnboxd.py", _LEGACY_DAEMON_PATTERN)):
        for pid in runner(["/usr/bin/pgrep", "-f", pat]).stdout.decode().split():
            if pid.isdigit() and pid != loaded_pid and pid not in seen_pids:
                seen_pids.add(pid)
                stuck_entries.append((pid, desc))
    kill_stuck = [
        PrivilegedStep((_SUDO, "/bin/kill", "-9", pid),
                       f"terminate stuck vpnbox daemon pid {pid} ({desc})", allow_failure=True)
        for pid, desc in stuck_entries
    ]
    if kill_stuck:
        # Insert after bootout + unload wait, immediately before bootstrap.
        insert_at = max(len(daemon_steps) - 1, 0)
        daemon_steps[insert_at:insert_at] = kill_stuck
    return steps + daemon_steps


def _hosts_block_aliases(hosts_text: str) -> list[str]:
    """Collect IPs listed inside any legacy (`# >>> vpnbox:<name> >>>`) or current vpnbox hosts block."""
    aliases: list[str] = []
    inside = False
    for line in hosts_text.splitlines():
        stripped = line.strip()
        if _HOSTS_MARK_RE.search(stripped):
            inside = True
            continue
        if _HOSTS_SED_END in stripped:
            inside = False
            continue
        if inside and stripped and not stripped.startswith("#"):
            ip = stripped.split()[0]
            if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ip):
                aliases.append(ip)
    return aliases


def residue_steps(
    *,
    profiles_file: Path,
    hosts_file: Path = Path("/etc/hosts"),
    docker: Sequence[str] = ("docker",),
    runner: RunnerFn = run_argv,
) -> list[PrivilegedStep]:
    """Root steps removing observed leftovers: scutil keys, legacy/current hosts blocks, lo0 aliases, containers."""
    steps: list[PrivilegedStep] = []
    listing = run_scutil_list(runner)
    for key in _SCUTIL_KEY_RE.findall(listing):
        steps.append(PrivilegedStep((_SUDO, "/bin/sh", "-c", f"printf 'remove %s\\n' '{key}' | /usr/sbin/scutil"),
                                    f"remove resolver key {key}"))
    try:
        hosts_text = hosts_file.read_text(encoding="utf-8")
    except OSError:
        hosts_text = ""
    if _HOSTS_MARK_RE.search(hosts_text):
        quoted_hosts = shlex.quote(str(hosts_file))
        # Backup via root-owned mktemp in /tmp (0600, O_EXCL) and strip legacy `# >>> vpnbox:<name>` + current blocks.
        edit_cmd = (
            f"bak=$(/usr/bin/mktemp /tmp/vpnbox-hosts.XXXXXX) && "
            f"/bin/cp {quoted_hosts} \"$bak\" && "
            f"/usr/bin/sed -i '' '/{_HOSTS_SED_BEGIN}/,/{_HOSTS_SED_END}/d' {quoted_hosts}"
        )
        steps.append(PrivilegedStep((_SUDO, "/bin/sh", "-c", edit_cmd),
                                    f"back up {hosts_file} via mktemp and remove vpnbox marker blocks"))
    present = set(_ALIAS_RE.findall(runner(["/sbin/ifconfig", "lo0"]).stdout.decode("utf-8", "replace")))
    candidate_ips: list[str] = list(_hosts_block_aliases(hosts_text))
    for profile in load_profiles(str(profiles_file)):
        candidate_ips.extend(profile.aliases.values())
    for ip in dict.fromkeys(candidate_ips):
        if ip in present:
            steps.append(PrivilegedStep((_SUDO, "/sbin/ifconfig", "lo0", "-alias", ip), f"remove lo0 alias {ip}"))
    running_containers = [
        name for name in runner([*docker, "ps", "-q", "--filter", "name=^vpnbox-"]).stdout.decode().split()
        if name
    ]
    for container in running_containers:
        steps.append(PrivilegedStep((*docker, "stop", container),
                                    f"stop running vpnbox tunnel container {container}", allow_failure=True))
    if steps:
        steps.append(PrivilegedStep((_SUDO, "/usr/bin/dscacheutil", "-flushcache"), "flush the resolver cache"))
        steps.append(PrivilegedStep((_SUDO, "/bin/launchctl", "kill", "SIGHUP", "system/com.apple.mDNSResponder"),
                                    "reload mDNSResponder", allow_failure=True))
    return steps


def run_scutil_list(runner: RunnerFn = run_argv) -> str:
    """List vpnbox resolver keys in the dynamic store (read-only; scutil reads commands from stdin)."""
    result = runner(["/bin/sh", "-c", "printf 'list State:/Network/Service/vpnbox-.*/DNS\\n' | /usr/sbin/scutil"])
    return result.stdout.decode("utf-8", "replace")


def verify_dns_restored(profiles_file: Path, *, runner: RunnerFn = run_argv) -> list[str]:
    """Return any profile target hosts still resolving to TEST-NET or loopback hijack addresses."""
    hijacked: list[str] = []
    seen_hosts: list[str] = []
    for profile in load_profiles(str(profiles_file)):
        for host in profile.aliases:
            if host not in seen_hosts:
                seen_hosts.append(host)
    for host in seen_hosts:
        out = runner(["/usr/bin/dscacheutil", "-q", "host", "-a", "name", host]).stdout.decode("utf-8", "replace")
        for line in out.splitlines():
            if line.startswith("ip_address:"):
                ip = line.split(":", 1)[1].strip()
                if ip.startswith(_TESTNET_PREFIXES):
                    hijacked.append(f"{host} ({ip})")
                break
    return hijacked


def uninstall_steps(
    spec: ServiceSpec,
    *,
    profiles_file: Path,
    docker: Sequence[str] = ("docker",),
    runner: RunnerFn = run_argv,
) -> list[PrivilegedStep]:
    """Root steps unloading the daemon, deleting staged code/credentials, cleaning residue, and verifying DNS."""
    profiles = load_profiles(str(profiles_file))
    steps = privileged_uninstall_steps(spec)
    steps.append(PrivilegedStep((_SUDO, "/bin/rm", "-rf", str(staged_dir(spec))), "delete the staged daemon copy"))
    for profile in profiles:
        steps.append(PrivilegedStep((_SUDO, "/usr/bin/security", "delete-generic-password", "-s",
                                     f"vpnbox-{profile.name}", KEYCHAIN),
                                    f"delete credentials for profile {profile.name}", allow_failure=True))
    steps.extend(residue_steps(profiles_file=profiles_file, docker=docker, runner=runner))
    hosts = list(dict.fromkeys(host for profile in profiles for host in profile.aliases))
    if hosts:
        quoted = " ".join(shlex.quote(h) for h in hosts)
        verify_script = (
            f"for h in {quoted}; do "
            "ip=$(/usr/bin/dscacheutil -q host -a name \"$h\" | /usr/bin/awk '/^ip_address:/{print $2; exit}'); "
            "case \"$ip\" in 192.0.2.*|198.51.100.*|203.0.113.*|127.*) "
            "printf 'still hijacked: %s -> %s\\n' \"$h\" \"$ip\" >&2; exit 1;; esac; done"
        )
        steps.append(PrivilegedStep(("/bin/sh", "-c", verify_script),
                                    "verify profile hostnames no longer resolve to TEST-NET/loopback hijack IPs"))
    return steps


def stop_stale_tunnels(image: str, *, docker: Sequence[str], runner: RunnerFn = run_argv) -> list[str]:
    """Stop `vpnbox-*` containers still running an older image; they redial on next use."""
    current = runner([*docker, "images", "-q", image]).stdout.decode().split()
    newest = current[0] if current else ""
    stopped: list[str] = []
    listing = runner([*docker, "ps", "--filter", "name=^vpnbox-", "--format", "{{.Names}}"]).stdout.decode().split()
    for name in listing:
        running = runner([*docker, "inspect", "-f", "{{.Image}}", name]).stdout.decode().strip()
        if newest and not running.removeprefix("sha256:").startswith(newest):
            runner([*docker, "stop", name])
            stopped.append(name)
    return stopped


def build_image_argv(image: str, *, docker: Sequence[str] = ("docker",)) -> list[str]:
    """`docker build` argv labelling the image with its inputs digest (no sudo needed)."""
    return [*docker, "build", "-q", "--label", f"{IMAGE_INPUTS_LABEL}={_inputs_digest()}", "-t", image,
            str(IMAGE_DIR)]


@contextmanager
def _docker_build_env(home: Path, *, probe_runner: Callable[..., ProcessResult] = run_argv) -> Iterator[dict[str, str]]:
    """Return an env for `docker build`, falling back to a temporary anonymous DOCKER_CONFIG if keychain fails."""
    env = dict(os.environ)
    path = env.get("PATH", os.defpath)
    user_docker = home / ".docker"
    user_cfg: dict[str, Any] = {}
    try:
        parsed = json.loads((user_docker / "config.json").read_bytes())
        if isinstance(parsed, dict):
            user_cfg = parsed
    except (OSError, ValueError):
        user_cfg = {}
    store = user_cfg.get("credsStore")
    current_context = env.get("DOCKER_CONTEXT") or (
        user_cfg.get("currentContext") if isinstance(user_cfg.get("currentContext"), str) else ""
    )
    helper = shutil.which(f"docker-credential-{store if isinstance(store, str) and store else 'osxkeychain'}", path=path)
    usable = False
    if helper is not None:
        try:
            probe = probe_runner(
                [helper, "get"], input_bytes=b"https://index.docker.io/v1/\n", timeout=5.0, max_output_bytes=0
            )
            usable = not probe.timed_out and probe.returncode == 0
        except OSError:
            usable = False
    if usable:
        env["DOCKER_CONFIG"] = str(user_docker)
        yield env
        return
    with tempfile.TemporaryDirectory(prefix="vpnbox-docker-") as tmp_root:
        root = Path(tmp_root)
        bindir = root / "bin"
        bindir.mkdir()
        nostore = bindir / "docker-credential-nostore"
        nostore.write_text('#!/bin/sh\necho "credentials not found in native keychain"\nexit 1\n', encoding="utf-8")
        nostore.chmod(0o755)
        tmp_cfg: dict[str, Any] = {"credsStore": "nostore"}
        if current_context:
            tmp_cfg["currentContext"] = current_context
            env["DOCKER_CONTEXT"] = current_context
        (root / "config.json").write_text(json.dumps(tmp_cfg, separators=(",", ":")) + "\n", encoding="utf-8")
        if (user_docker / "contexts").is_dir():
            shutil.copytree(user_docker / "contexts", root / "contexts", symlinks=True)
        if (user_docker / "cli-plugins").is_dir():
            os.symlink(user_docker / "cli-plugins", root / "cli-plugins")
        env["DOCKER_CONFIG"] = str(root)
        env["PATH"] = os.pathsep.join([str(bindir), path])
        yield env


def build_image(
    image: str,
    *,
    home: Path,
    docker: Sequence[str] = ("docker",),
    runner: Callable[..., ProcessResult] = run_argv,
) -> list[str]:
    """Build the image with a credential-free Docker config when the keychain helper cannot answer."""
    with _docker_build_env(home) as env:
        result = runner(build_image_argv(image, docker=docker), env=env, timeout=900)
        if result.timed_out or result.returncode != 0:
            raise RuntimeError(f"vpnbox image build failed: {result.stderr.decode('utf-8', 'replace').strip()}")
    return stop_stale_tunnels(image, docker=docker, runner=lambda argv: runner(argv))


def _default_staging_dir() -> Path:
    return plugin_state_dir("launchd-daemons")


def wrapper_manifest() -> dict[str, Any]:
    """Return VPNBox's declarative standalone wrapper manifest (pure data, no I/O)."""
    return {
        "schema_version": 1,
        "name": "vpnbox",
        "package": "vpnbox",
        "description": "On-demand containerized OpenConnect VPN daemon with DNS hijack and root runbook management.",
        "cli": {
            "binary": "vpnbox-manage",
            "module": "vpnbox.manage",
            "commands": [
                {
                    "name": "vpnbox",
                    "entrypoint": "vpnbox.manage:main",
                    "usage": (
                        "vpnbox [--wrapper-manifest] [--profiles PATH] "
                        "[check|status|build|install|uninstall|set-credential ...]"
                    ),
                }
            ],
        },
        "phases": [
            {
                "name": "vpnbox-check",
                "entrypoint": "vpnbox.manage:check",
                "kind": "probe",
                "title": "vpnbox read-only check",
                "description": "vpnbox read-only drift and liveness check",
                "argv": ["vpnbox", "--profiles", "{vpnbox_profiles}", "check"],
                "when_installed": "vpnbox",
                "after": ["tmux", "claude-kill-guard", "claude-explain-hook"],
                "before": ["model-drift", "host"],
                "dry_run_args": ["--dry-run"],
                "json_args": ["--json"],
            }
        ],
        "commands": {
            "vpnbox": {
                "argv": ["vpnbox", "--profiles", "{vpnbox_profiles}"],
                "when_installed": "vpnbox",
                "description": "On-demand containerized OpenConnect VPN daemon management",
            }
        },
        "requires": {
            "brew_casks": ["orbstack"],
            "python": ["vpnbox>=0.1.0"],
        },
        "launch_daemons": [
            {
                "label": "org.macos-platform.vpnbox",
                "domain": "system",
                "keep_alive": True,
                "staged_files": list(DAEMON_FILES) + [STAGED_PROFILES],
                "control_port": CTRL_PORT,
            }
        ],
    }


def _default_spec(
    *,
    label: str = "org.macos-platform.vpnbox",
    staged: Path = Path("/usr/local/libexec/macos-platform/vpnbox"),
    python_bin: str = "/usr/bin/python3",
    stdout_path: str | None = "/tmp/vpnbox.log",
    stderr_path: str | None = "/tmp/vpnbox.err",
) -> ServiceSpec:
    return ServiceSpec(
        label=label,
        domain="system",
        keep_alive=True,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
        program_arguments=[python_bin, str(staged / "daemon.py"), str(staged / STAGED_PROFILES)],
    )


def _add_common_vpnbox_args(parser: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    d = argparse.SUPPRESS if suppress_defaults else None
    parser.add_argument("--profiles", default=d, help="Path to profiles.conf.")
    parser.add_argument("--profile", default=d, help="Optional MaCtrl profile YAML (for service_retired_labels).")
    parser.add_argument(
        "--label",
        default=argparse.SUPPRESS if suppress_defaults else "org.macos-platform.vpnbox",
        help="LaunchDaemon label.",
    )
    parser.add_argument(
        "--staged-dir",
        default=argparse.SUPPRESS if suppress_defaults else "/usr/local/libexec/macos-platform/vpnbox",
        help="Root-owned staged daemon directory.",
    )
    parser.add_argument(
        "--python",
        default=argparse.SUPPRESS if suppress_defaults else "/usr/bin/python3",
        help="Python interpreter declared in the LaunchDaemon.",
    )
    parser.add_argument(
        "--image",
        default=argparse.SUPPRESS if suppress_defaults else "macos-platform-vpnbox",
        help="Container image name.",
    )
    parser.add_argument(
        "--daemon-dir",
        default=argparse.SUPPRESS if suppress_defaults else "/Library/LaunchDaemons",
        help="LaunchDaemons directory.",
    )
    parser.add_argument(
        "--staging-dir",
        default=argparse.SUPPRESS if suppress_defaults else str(_default_staging_dir()),
        help="Local plist staging directory for install runbook.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=argparse.SUPPRESS if suppress_defaults else False,
        help="Print planned actions without executing probes or staging files.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=argparse.SUPPRESS if suppress_defaults else False,
        help="Emit JSON output.",
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    prompt_account: Callable[[str], str] = input,
    prompt_password: Callable[[str], str] = getpass.getpass,
    runner: Callable[..., ProcessResult] = run_argv,
) -> int:
    """Standalone CLI: `--wrapper-manifest`, `check`, `status`, `install`, `uninstall`, and `set-credential`."""
    parser = argparse.ArgumentParser(prog="vpnbox.manage", description=__doc__)
    parser.add_argument("--wrapper-manifest", action="store_true", help="Print the wrapper manifest JSON and exit.")
    _add_common_vpnbox_args(parser, suppress_defaults=False)
    sub = parser.add_subparsers(dest="command")

    cred = sub.add_parser("set-credential", help="Store a profile password in System.keychain via security -i stdin.")
    cred.add_argument("profile", help="vpnbox profile name (e.g. corp).")
    cred.add_argument("--account", default=None, help="Username; prompted if omitted or placeholder.")
    cred.add_argument("--keychain", default=KEYCHAIN, help="Target keychain path (default System.keychain).")

    chk = sub.add_parser("check", help="Read-only drift and liveness check for vpnbox.")
    _add_common_vpnbox_args(chk, suppress_defaults=True)

    st = sub.add_parser("status", help="Alias for `check`: read-only drift and liveness check for vpnbox.")
    _add_common_vpnbox_args(st, suppress_defaults=True)

    bld = sub.add_parser("build", help="Build the vpnbox container image (no sudo needed).")
    _add_common_vpnbox_args(bld, suppress_defaults=True)

    inst = sub.add_parser("install", help="Build image if needed, stage plist, and print root install runbook.")
    _add_common_vpnbox_args(inst, suppress_defaults=True)
    inst.add_argument("--account", default="<account>", help="Account hint for credential steps.")
    inst.add_argument("--retire-label", action="append", default=[], help="Legacy LaunchDaemon label to retire.")
    inst.add_argument("--no-build", action="store_true", help="Skip automatic Docker image build during install.")

    uninst = sub.add_parser("uninstall", help="Print root runbook steps to uninstall vpnbox and clean residue.")
    _add_common_vpnbox_args(uninst, suppress_defaults=True)

    args = parser.parse_args(list(argv) if argv is not None else sys.argv[1:])
    if args.wrapper_manifest:
        print(json.dumps(wrapper_manifest(), ensure_ascii=False, indent=2), flush=True)
        return 0
    command = args.command
    if command is None:
        if args.profiles is not None:
            command = "check"
        else:
            parser.error("a subcommand or --profiles PATH is required (or pass --wrapper-manifest)")
    if command == "set-credential":
        account = args.account
        if not account or account == "<account>":
            account = prompt_account(f"Account for vpnbox-{args.profile}: ").strip()
        password = prompt_password(f"Password for vpnbox-{args.profile} ({account}): ")
        set_credential(args.profile, account, password, keychain=args.keychain, runner=runner)
        print(f"stored vpnbox-{args.profile} in {args.keychain}", flush=True)
        return 0
    if command == "build":
        if args.dry_run:
            payload = {"status": "ok", "dry_run": True, "image": args.image, "argv": build_image_argv(args.image)}
            if args.json_output:
                print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
            else:
                print(f"would build vpnbox image {args.image}", flush=True)
            return 0
        stopped = build_image(args.image, home=Path.home(), runner=runner)
        payload = {"status": "ok", "image": args.image, "stopped_stale_tunnels": stopped}
        if args.json_output:
            print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
        else:
            print(f"built vpnbox image {args.image}", flush=True)
            if stopped:
                print(f"stopped stale tunnels: {', '.join(stopped)}", flush=True)
        return 0
    if not args.profiles:
        parser.error(f"--profiles PATH is required for {command}")
    profiles_path = Path(args.profiles).expanduser()
    spec = _default_spec(label=args.label, staged=Path(args.staged_dir), python_bin=args.python)
    if command in ("check", "status"):
        if args.dry_run:
            payload: dict[str, Any] = {
                "status": "ok",
                "dry_run": True,
                "label": spec.label,
                "profiles": str(profiles_path),
                "staged_dir": str(staged_dir(spec)),
                "image": args.image,
                "daemon_dir": args.daemon_dir,
            }
            if args.json_output:
                print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
            else:
                print(f"would check vpnbox {spec.label} (profiles={profiles_path}, image={args.image})", flush=True)
            return 0
        if args.json_output:
            with contextlib.redirect_stdout(sys.stderr):
                state = check(
                    spec,
                    profiles_file=profiles_path,
                    image=args.image,
                    daemon_dir=Path(args.daemon_dir),
                    runner=runner,
                )
        else:
            state = check(
                spec,
                profiles_file=profiles_path,
                image=args.image,
                daemon_dir=Path(args.daemon_dir),
                runner=runner,
            )
        payload = {
            "status": "ok" if state.current else "failed",
            "current": state.current,
            "installed": state.installed,
            "staged_current": state.staged_current,
            "plist_current": state.plist_current,
            "credentials_present": state.credentials_present,
            "loaded": state.loaded,
            "hijack_listening": state.hijack_listening,
            "control_listening": state.control_listening,
            "image": state.image,
            "notes": list(state.notes),
        }
        if args.json_output:
            print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
        else:
            verdict = "current" if state.current else "drift"
            print(f"{spec.label}: {verdict} (image={state.image}, loaded={state.loaded}, "
                  f"hijack={state.hijack_listening})", flush=True)
            for note in state.notes:
                print(f"note: {note}", flush=True)
        return 0 if state.current else 1
    if command == "install":
        staging_path = Path(args.staging_dir).expanduser()
        if args.dry_run:
            payload = {
                "status": "ok",
                "dry_run": True,
                "label": spec.label,
                "profiles": str(profiles_path),
                "staging_dir": str(staging_path),
                "image": args.image,
            }
            if args.json_output:
                print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
            else:
                print(f"would build image {args.image} and stage install runbook for {spec.label} (profiles={profiles_path})", flush=True)
            return 0
        retired = [*_retired_labels_from_profile(spec.label, args.profile), *(args.retire_label or ())]
        image_built = False
        stopped_tunnels: list[str] = []

        def _prepare_install() -> tuple[list[PrivilegedStep], list[PrivilegedStep], bool, list[str], str | None]:
            built = False
            stopped: list[str] = []
            if not getattr(args, "no_build", False):
                img_state = image_state(args.image, docker=("docker",), runner=runner)
                if img_state == "unknown":
                    return (
                        [],
                        [],
                        False,
                        [],
                        "Docker engine is unreachable (image state unknown); start OrbStack/Docker "
                        "before running `vpnbox install` (or pass `--no-build` to skip image build).",
                    )
                if img_state in ("missing", "stale"):
                    stopped = build_image(args.image, home=Path.home(), runner=runner)
                    built = True
            names = list(tunnel_profiles(profiles_path))
            missing_names = missing_credential_profiles(names, runner=runner)
            creds = credential_steps(missing_names, account=args.account) if missing_names else []
            steps = install_steps(
                spec,
                profiles_file=profiles_path,
                staging_dir=staging_path,
                retired_labels=retired,
                daemon_dir=Path(args.daemon_dir),
                runner=runner,
            )
            return creds, steps, built, stopped, None

        if args.json_output:
            with contextlib.redirect_stdout(sys.stderr):
                creds, steps, image_built, stopped_tunnels, engine_error = _prepare_install()
        else:
            creds, steps, image_built, stopped_tunnels, engine_error = _prepare_install()
        if engine_error is not None:
            if args.json_output:
                print(json.dumps({
                    "status": "failed",
                    "error": "engine_unavailable",
                    "message": engine_error,
                    "label": spec.label,
                    "image": args.image,
                    "image_built": False,
                }, ensure_ascii=False, indent=2), flush=True)
            else:
                print(engine_error, file=sys.stderr, flush=True)
            return 1
        # Store any missing credentials BEFORE staging/bootstrapping the daemon (legacy sync-vpnbox.sh:290-330).
        runbook = render_runbook([*creds, *steps]).rstrip("\n")
        if args.json_output:
            print(json.dumps({
                "status": "ok",
                "label": spec.label,
                "profiles": str(profiles_path),
                "staging_dir": str(staging_path),
                "image": args.image,
                "image_built": image_built,
                "stopped_stale_tunnels": stopped_tunnels,
                "privileged_runbook": runbook,
            }, ensure_ascii=False, indent=2), flush=True)
        else:
            print(runbook, flush=True)
        return 0
    if command == "uninstall":
        if args.dry_run:
            payload = {
                "status": "ok",
                "dry_run": True,
                "label": spec.label,
                "profiles": str(profiles_path),
            }
            if args.json_output:
                print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
            else:
                print(f"would plan uninstall runbook for {spec.label} (profiles={profiles_path})", flush=True)
            return 0
        if args.json_output:
            with contextlib.redirect_stdout(sys.stderr):
                steps = uninstall_steps(spec, profiles_file=profiles_path, runner=runner)
        else:
            steps = uninstall_steps(spec, profiles_file=profiles_path, runner=runner)
        runbook = render_runbook(steps).rstrip("\n")
        if args.json_output:
            print(json.dumps({
                "status": "ok",
                "label": spec.label,
                "profiles": str(profiles_path),
                "privileged_runbook": runbook,
            }, ensure_ascii=False, indent=2), flush=True)
        else:
            print(runbook, flush=True)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
