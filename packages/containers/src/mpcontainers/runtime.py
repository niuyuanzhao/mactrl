"""OrbStack CLI wiring, Docker client configuration and the credential-free fallback configuration."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mpcore.fs import write_file_locked
from mpcore.process import ProcessResult, run_argv
from mpcore.resource import ResourceSpec, ResourceStore

CLI_TOOLS = ("docker", "orbctl", "orb")
CLI_PLUGINS = ("docker-compose", "docker-buildx")
COMPLETIONS = (("docker", "_docker"), ("orbctl", "_orbctl"), ("orb", "_orb"))
_REGISTRY_PROBE = b"https://index.docker.io/v1/\n"
_NOSTORE_HELPER = (
    "#!/bin/sh\n"
    "# Answers every credential lookup with Docker's not-found message so pulls fall back to anonymous.\n"
    'echo "credentials not found in native keychain"\n'
    "exit 1\n"
)
_PASSTHROUGH_ENV = ("HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "LC_ALL", "SSH_AUTH_SOCK")

EnvRunner = Callable[..., ProcessResult]


def orbstack_xbin(app: str) -> Path:
    return Path(app) / "Contents" / "MacOS" / "xbin"


def orbstack_installed(app: str) -> bool:
    """True when the OrbStack application bundle ships its CLI directory."""
    return orbstack_xbin(app).is_dir()


VMGR_MARKER = "OrbStack Helper vmgr"


def orbstack_vm_owner(
    app: str, *, runner: Callable[[Sequence[str]], ProcessResult] = run_argv,
    responsible: Callable[[int], int | None] | None = None, executable: Callable[[int], str | None] | None = None,
) -> str:
    """One line naming the process macOS holds responsible for the OrbStack VM manager.

    The VM stops when its responsible process exits, so it must be the OrbStack app itself rather than a terminal
    or agent that ran `orbctl start`. Format: `vmgr=<pid> responsible=<pid> (<executable>) ok|NOT-ORBSTACK-APP`,
    or `vmgr not found` / `vmgr owner unknown (<reason>)`.
    """
    if responsible is None or executable is None:
        from mpcore.process import executable_path, responsible_pid
        responsible = responsible or responsible_pid
        executable = executable or executable_path
    try:
        listing = runner(["/bin/ps", "-axww", "-o", "pid=,command="])
    except OSError as exc:
        return f"vmgr owner unknown (ps could not run, errno {exc.errno})"
    if listing.timed_out or listing.returncode != 0:
        return "vmgr owner unknown (ps failed)"
    vmgr = next((int(pid) for pid, _, command in (line.strip().partition(" ") for line in
                 listing.stdout.decode("utf-8", "replace").splitlines())
                 if pid.isdigit() and VMGR_MARKER in command), None)
    if vmgr is None:
        return "vmgr not found"
    owner = responsible(vmgr)
    path = executable(owner) if owner else None
    expected = os.path.realpath(Path(app) / "Contents" / "MacOS" / "OrbStack")
    verdict = "ok" if path == expected else "NOT-ORBSTACK-APP"
    return f"vmgr={vmgr} responsible={owner or 0} ({path or '?'}) {verdict}"


def base_path(home: Path, app: str, inherited: str) -> str:
    """PATH with user links and OrbStack tools first, matching the order the CLI links rely on."""
    entries = [str(home / ".local" / "bin"), str(home / ".orbstack" / "bin"), str(orbstack_xbin(app)),
               "/opt/homebrew/bin", "/usr/local/bin", *[p for p in inherited.split(os.pathsep) if p]]
    seen: list[str] = []
    for entry in entries:
        if entry not in seen:
            seen.append(entry)
    return os.pathsep.join(seen)


def _replace_symlink(link: Path, target: Path) -> bool:
    try:
        if link.is_symlink() and os.readlink(link) == str(target):
            return False
    except OSError:
        pass
    link.parent.mkdir(parents=True, exist_ok=True)
    temporary = link.with_name(f".{link.name}.mp-link")
    temporary.unlink(missing_ok=True)
    os.symlink(target, temporary)
    os.replace(temporary, link)
    return True


def link_orbstack_cli(app: str, home: Path) -> list[str]:
    """Link the OrbStack docker/orbctl/orb tools into ~/.local/bin and Compose/Buildx into Docker's plugin dir."""
    xbin = orbstack_xbin(app)
    if not xbin.is_dir():
        raise FileNotFoundError(
            f"OrbStack CLI directory {xbin} is missing; install the orbstack cask before managing containers."
        )
    changed = []
    linked_any = False
    for names, directory in ((CLI_TOOLS, home / ".local" / "bin"), (CLI_PLUGINS, home / ".docker" / "cli-plugins")):
        for name in names:
            source = xbin / name
            if source.is_file() and os.access(source, os.X_OK):
                linked_any = True
                if _replace_symlink(directory / name, source):
                    changed.append(str(directory / name))
    if not linked_any:
        raise FileNotFoundError(f"OrbStack CLI directory {xbin} contains no docker or orbctl executables.")
    return changed


def sync_docker_config(home: Path, daemon_config: Mapping[str, Any], cli_patch: Mapping[str, Any]) -> list[str]:
    """Write the declared engine config and deep-merge the client patch into ~/.docker/config.json."""
    changed = []
    daemon = ResourceStore(ResourceSpec(path=home / ".docker" / "daemon.json", codec="json", optional=True,
                                        default_factory=dict))
    if daemon.read().value != dict(daemon_config):
        daemon.save(dict(daemon_config))
        changed.append(str(home / ".docker" / "daemon.json"))
    client_path = home / ".docker" / "config.json"
    client = ResourceStore(ResourceSpec(path=client_path, codec="json", optional=True, default_factory=dict))
    if not client_path.exists():
        client.save(dict(cli_patch))
        changed.append(str(client_path))
        return changed
    current = client.read().value
    if not isinstance(current, dict):
        raise ValueError(f"{client_path} must contain a JSON object.")
    if cli_patch and client.save(dict(cli_patch), merge_mode="deep_merge").value != current:
        changed.append(str(client_path))
    return changed


def write_completions(target_dir: Path, runner: Callable[[Sequence[str]], ProcessResult]) -> tuple[list[str], list[str]]:
    """Generate zsh completions for docker, orbctl and orb; return written files and per-tool failures."""
    written, failures = [], []
    for tool, filename in COMPLETIONS:
        try:
            result = runner([tool, "completion", "zsh"])
        except OSError as exc:
            failures.append(f"{tool}: could not run (errno {exc.errno})")
            continue
        if result.timed_out or result.returncode != 0 or not result.stdout.strip():
            failures.append(f"{tool}: completion generation failed")
            continue
        target = target_dir / filename
        try:
            if target.read_bytes() == result.stdout:
                continue
        except FileNotFoundError:
            pass
        write_file_locked(target, result.stdout, file_mode=0o644)
        written.append(str(target))
    return written, failures


@dataclass(frozen=True)
class DockerClientConfig:
    """The DOCKER_CONFIG directory to use and PATH entries that must precede the base PATH."""

    config_dir: Path
    path_prefix: tuple[str, ...]
    anonymous: bool


class DockerConfigChooser:
    """Choose the user's Docker config when its credential helper answers, else a credential-free copy."""

    def __init__(self, home: Path, *, path: str, runner: EnvRunner = run_argv, probe_timeout: float = 5.0) -> None:
        self._home = home
        self._path = path
        self._runner = runner
        self._probe_timeout = probe_timeout
        self._selected: DockerClientConfig | None = None
        self._temporary: Path | None = None

    def _helper(self) -> str | None:
        store = None
        try:
            store = json.loads((self._home / ".docker" / "config.json").read_bytes()).get("credsStore")
        except (OSError, ValueError, AttributeError):
            store = None
        # Docker on macOS auto-detects osxkeychain when the config names no store.
        name = store if isinstance(store, str) and store else "osxkeychain"
        return shutil.which(f"docker-credential-{name}", path=self._path)

    def keychain_usable(self) -> bool:
        """Ask the credential helper exactly what a pull asks; never retain its output."""
        helper = self._helper()
        if helper is None:
            return False
        try:
            result = self._runner([helper, "get"], input_bytes=_REGISTRY_PROBE, timeout=self._probe_timeout,
                                  max_output_bytes=0)
        except OSError:
            return False
        return not result.timed_out and result.returncode == 0

    def _credential_free(self) -> Path:
        root = Path(tempfile.mkdtemp(prefix="mpcontainers-docker-"))
        self._temporary = root
        (root / "bin").mkdir()
        helper = root / "bin" / "docker-credential-nostore"
        helper.write_text(_NOSTORE_HELPER, encoding="utf-8")
        helper.chmod(0o755)
        (root / "config.json").write_text('{"credsStore":"nostore"}\n', encoding="utf-8")
        user = self._home / ".docker"
        # Contexts and CLI plugins must stay visible or Compose and Buildx disappear.
        if (user / "contexts").is_dir():
            shutil.copytree(user / "contexts", root / "contexts", symlinks=True)
        if (user / "cli-plugins").is_dir():
            os.symlink(user / "cli-plugins", root / "cli-plugins")
        return root

    def select(self) -> DockerClientConfig:
        """Probe once per instance and return the chosen configuration."""
        if self._selected is None:
            if self.keychain_usable():
                self._selected = DockerClientConfig(self._home / ".docker", (), anonymous=False)
            else:
                root = self._credential_free()
                self._selected = DockerClientConfig(root, (str(root / "bin"),), anonymous=True)
        return self._selected

    def close(self) -> None:
        """Delete the temporary credential-free configuration, if one was created."""
        if self._temporary is not None:
            shutil.rmtree(self._temporary, ignore_errors=False)
            self._temporary = None
            self._selected = None

    def __enter__(self) -> DockerConfigChooser:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def docker_environment(
    *, home: Path, path: str, client: DockerClientConfig | None, inherited: Mapping[str, str],
    extra: Mapping[str, str],
) -> dict[str, str]:
    """Minimal environment for docker and Compose: identity, PATH, DOCKER_CONFIG and declared variables."""
    env = {key: inherited[key] for key in _PASSTHROUGH_ENV if inherited.get(key)}
    env["HOME"] = str(home)
    env["PATH"] = os.pathsep.join([*(client.path_prefix if client else ()), path])
    if client is not None:
        env["DOCKER_CONFIG"] = str(client.config_dir)
    env.update(extra)
    return env
