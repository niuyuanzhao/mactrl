"""Machine profiles and adapters for LaunchAgents and installed package names."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from mpcore.launchd import DEFAULT_DAEMON_DIR, LaunchdAdapter, ServiceSpec, default_dependents_probe
from mpcore.paths import profile_env_vars
from mpcore.process import ProcessResult, run_argv
from mpcore.reconcile import PlanAction, ResourceAdapter, ResourceItem
from mpcore.resource import Codec, ManifestError, ResourceSpec, SnapshotLoader
from mpcli.machine import NODE_ROOT_PARTS, RUST_ROOT_PARTS, MachineSettings
from mpcli.phases import PHASES, PHASE_NAMES
from mpcli.plugins import (
    ExternalCommandSpec,
    ExternalInventorySpec,
    ExternalPhaseSpec,
    PluginLoadSpec,
    normalize_brew_formula,
    plan_phase_order,
    resolve_profile_plugins,
)
from mphost.settings import HostSettings, settings_for_profile

RunnerFn = Callable[[Sequence[str]], ProcessResult]
_CODECS: dict[str, Codec] = {".yaml": "yaml", ".yml": "yaml", ".json": "json", ".toml": "toml"}
_PRESENT = "present"


@dataclass(frozen=True)
class _Manager:
    names: str
    list_args: tuple[str, ...]
    install_args: tuple[str, ...]
    remove_args: tuple[str, ...]
    local_suffixes: tuple[str, ...] = ()


_MANAGERS = {
    "brew": _Manager(r"(?:[\w-]+/[\w-]+/)?[\w][\w.+@-]*", ("list", "--formula", "--full-name", "-1"),
                     ("install", "--formula"), ("uninstall", "--formula"), (".tar.gz", ".tgz", ".rb")),
    "npm": _Manager(r"(?:@[\w-][\w.-]*/)?[\w][\w.-]*", (), ("install", "-g"), ("uninstall", "-g"),
                    (".tgz", ".tar.gz", ".tar")),
    "uv": _Manager(r"[a-z0-9][a-z0-9-]*", ("tool", "list"), ("tool", "install"), ("tool", "uninstall")),
    "cargo": _Manager(r"[\w][\w-]*", ("install", "--list"), ("install",), ("uninstall",)),
}


def _package(spec: _Manager, name: str) -> str:
    if name.casefold().endswith(spec.local_suffixes) or not re.fullmatch(spec.names, name, flags=re.ASCII):
        raise ValueError("Expected an installed package name, not a flag, local file, path, URL, or version constraint.")
    return name


def _has_relative_plugin_source(plugins: Sequence[PluginLoadSpec]) -> bool:
    for spec in plugins:
        if spec.manifest is not None and not Path(spec.manifest).expanduser().is_absolute():
            return True
        if spec.source is not None and spec.source.startswith("path:"):
            if not Path(spec.source[5:].strip()).expanduser().is_absolute():
                return True
    return False


def _validate_resolved_plugins(profile: PlatformProfile, *, resolved: Any | None = None) -> Any:
    if resolved is None:
        resolved = resolve_profile_plugins(profile)
    if resolved.phases:
        plan_phase_order(PHASES, resolved.phases)
    has_uncached = any(plugin.status == "uncached" for plugin in resolved.plugins)
    if not has_uncached:
        valid_phases = PHASE_NAMES | {spec.name for spec in resolved.phases}
        unknown_skips = set(profile.machine.skip_phases) - valid_phases
        if unknown_skips:
            raise ValueError(f"Unknown phase name(s) in skip_phases: {', '.join(sorted(unknown_skips))}.")
        all_labels = {service.label for service in profile.services} | {
            entry.spec.label for entry in resolved.services
        }
        has_inactive = any(not plugin.active for plugin in resolved.plugins)
        if not has_inactive:
            unknown_svc_mods = set(profile.service_modules) - all_labels
            if unknown_svc_mods:
                raise ValueError(
                    f"Module gates reference undeclared service(s): {', '.join(sorted(unknown_svc_mods))}."
                )
            unknown_retired = set(profile.service_retired_labels) - all_labels
            if unknown_retired:
                import warnings

                warnings.warn(
                    f"Ignoring service_retired_labels for absent/removed service(s): {', '.join(sorted(unknown_retired))}.",
                    UserWarning,
                    stacklevel=2,
                )
    return resolved


def _expand_service_templates(services: Sequence[ServiceSpec], profile: PlatformProfile) -> list[ServiceSpec]:
    from mpcli.plugins import expand_placeholders

    if not services:
        return []
    expanded: list[ServiceSpec] = []
    for spec in services:
        def _sub(value: str | None) -> str | None:
            return None if value is None else expand_placeholders(value, profile)

        updates: dict[str, Any] = {
            "program": _sub(spec.program),
            "program_arguments": [expand_placeholders(arg, profile) for arg in spec.program_arguments],
            "working_directory": _sub(spec.working_directory),
            "stdout_path": _sub(spec.stdout_path),
            "stderr_path": _sub(spec.stderr_path),
            "plist_dir": _sub(spec.plist_dir),
            "watch_paths": [expand_placeholders(item, profile) for item in spec.watch_paths],
            "environment_variables": {
                key: expand_placeholders(val, profile)
                for key, val in spec.environment_variables.items()
            },
        }
        expanded.append(spec.model_copy(update=updates))
    return expanded


def _expand_retired_roots(roots: Sequence[str], profile: PlatformProfile) -> list[str]:
    from mpcli.plugins import expand_placeholders

    expanded: list[str] = []
    for raw in roots:
        substituted = expand_placeholders(raw, profile)
        expanded.append(str(Path(substituted).expanduser()))
    return expanded


class PlatformProfile(BaseModel):
    """Machine declaration; module maps gate service labels, managers, or manager:name items."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    state_dir: str
    cache_dir: str
    source_dir: str | None = None
    enabled_modules: list[str] = Field(default_factory=list)
    services: list[ServiceSpec] = Field(default_factory=list)
    packages: dict[str, list[str]] = Field(default_factory=dict)
    service_modules: dict[str, str] = Field(default_factory=dict)
    service_retired_labels: dict[str, list[str]] = Field(default_factory=dict)
    console_script_retired_roots: list[str] = Field(default_factory=list)
    package_modules: dict[str, str] = Field(default_factory=dict)
    machine: MachineSettings = Field(default_factory=MachineSettings)
    host: HostSettings = Field(default_factory=HostSettings)
    plugins: list[PluginLoadSpec] = Field(default_factory=list)
    external_phases: list[ExternalPhaseSpec] = Field(default_factory=list)
    external_commands: dict[str, ExternalCommandSpec] = Field(default_factory=dict)
    external_inventory: list[ExternalInventorySpec] = Field(default_factory=list)
    profile_path: str | None = Field(default=None, exclude=True)

    @field_validator("state_dir", "cache_dir")
    @classmethod
    def _path(cls, value: str) -> str:
        if not value.strip() or "\0" in value:
            raise ValueError("Directory path must be nonempty and contain no NUL bytes.")
        if not (value.startswith("/") or value.startswith("~/")):
            raise ValueError("Directory path must be absolute or start with '~/'.")
        return value

    @field_validator("console_script_retired_roots")
    @classmethod
    def _retired_roots(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in value:
            if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
                raise ValueError("Retired console-script root must be nonempty and contain no NUL bytes.")
            if not (raw.startswith("/") or raw.startswith("~/") or raw == "~" or raw.startswith("{home}")):
                raise ValueError("Retired console-script root must be absolute or start with '~/' or '{home}'.")
            cleaned.append(raw)
        return cleaned

    @field_validator("external_commands")
    @classmethod
    def _command_names(cls, value: dict[str, ExternalCommandSpec]) -> dict[str, ExternalCommandSpec]:
        for name in value:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name):
                raise ValueError(f"Invalid external command name {name!r}.")
        return value

    @model_validator(mode="after")
    def _declarations(self) -> PlatformProfile:
        labels = {service.label for service in self.services}
        if len(labels) != len(self.services):
            raise ValueError("Service labels must be unique.")
        package_keys = set(self.packages)
        for manager, names in self.packages.items():
            if manager not in _MANAGERS:
                raise ValueError("Unsupported package manager; expected brew, npm, uv, or cargo.")
            if len(set(names)) != len(names):
                raise ValueError("Package names must be unique per manager.")
            package_keys.update(f"{manager}:{_package(_MANAGERS[manager], name)}" for name in names)
        # brew gates may name formulae, casks, or taps of the Homebrew declaration (homebrew.toml).
        undeclared = {
            key for key in self.package_modules.keys() - package_keys
            if not key.startswith(("brew:", "brew-cask:", "brew-tap:"))
        }
        if undeclared or (not self.plugins and self.service_modules.keys() - labels):
            raise ValueError("Module gates must reference declared services or packages.")
        if not self.plugins and self.service_retired_labels.keys() - labels:
            import warnings

            absent = sorted(self.service_retired_labels.keys() - labels)
            warnings.warn(
                f"Ignoring service_retired_labels for absent/removed service(s): {', '.join(absent)}.",
                UserWarning,
                stacklevel=2,
            )
        for active_label, retired_list in self.service_retired_labels.items():
            seen_retired: set[str] = set()
            for retired in retired_list:
                if (
                    not isinstance(retired, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", retired)
                    or ".." in retired
                ):
                    raise ValueError(f"Invalid retired launchd label {retired!r}.")
                if retired == active_label:
                    raise ValueError(f"Retired label {retired!r} must be distinct from active service label.")
                if retired in seen_retired:
                    raise ValueError(f"Duplicate retired label {retired!r} for service {active_label!r}.")
                seen_retired.add(retired)
        modules = [
            *self.enabled_modules,
            *self.service_modules.values(),
            *self.package_modules.values(),
            *(spec.module for spec in self.plugins if spec.module is not None),
        ]
        if any(not module or module != module.strip() for module in modules):
            raise ValueError("Module names must be nonempty and have no surrounding whitespace.")
        inv_names = [spec.name for spec in self.external_inventory]
        if len(set(inv_names)) != len(inv_names):
            raise ValueError("external_inventory names must be unique.")
        if not _has_relative_plugin_source(self.plugins):
            _validate_resolved_plugins(self)
        return self


def profile_env(profile: Any, *, env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return canonical ``MACTRL_STATE_DIR``, ``MACTRL_CACHE_DIR``, and ``MACTRL_CONFIG_DIR`` for ``profile``."""
    raw_profile_path = getattr(profile, "profile_path", None)
    explicit_config = str(Path(raw_profile_path).expanduser().parent) if raw_profile_path else None
    return profile_env_vars(
        state=getattr(profile, "state_dir", None),
        cache=getattr(profile, "cache_dir", None),
        config=explicit_config,
        profile_path=raw_profile_path,
        env=env,
    )


def export_profile_env(
    profile: Any,
    *,
    target: MutableMapping[str, str] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Populate ``target`` (default ``os.environ``) with ``MACTRL_*`` dirs, ``MACTRL_ENABLED_MODULES``, and ``MACTRL_SOURCE_DIR``."""
    from mpcli.plugins import resolve_source_dir

    resolved = profile_env(profile, env=env)
    if hasattr(profile, "enabled_modules"):
        mods = [str(m).strip() for m in (getattr(profile, "enabled_modules", ()) or ()) if str(m).strip()]
        resolved["MACTRL_ENABLED_MODULES"] = ",".join(mods)
    src_dir = resolve_source_dir(profile, env=env)
    if src_dir is not None:
        resolved["MACTRL_SOURCE_DIR"] = str(src_dir)
    dest = os.environ if target is None else target
    dest.update(resolved)
    return resolved


def effective_services(profile: PlatformProfile, *, resolved: Any | None = None) -> tuple[list[ServiceSpec], dict[str, str]]:
    """Return merged plugin-owned + profile-declared services (expanded) and effective service module gates."""
    resolved = resolve_profile_plugins(profile) if resolved is None else resolved
    by_label = {entry.spec.label: entry.spec for entry in resolved.services}
    merged_modules = {entry.spec.label: entry.module for entry in resolved.services if entry.module}
    for spec in profile.services:
        by_label[spec.label] = spec
    merged_modules.update(profile.service_modules)
    return _expand_service_templates(list(by_label.values()), profile), merged_modules


def service_require_paths(profile: Any, *, resolved: Any | None = None) -> dict[str, tuple[str, ...]]:
    """Return expanded prerequisite paths declared by active plugin services (D-41, S-53)."""
    from mpcli.plugins import expand_placeholders

    if not getattr(profile, "plugins", ()):
        return {}
    if resolved is None:
        try:
            resolved = resolve_profile_plugins(profile)
        except (OSError, ValueError):
            return {}
    return {
        entry.spec.label: tuple(str(Path(expand_placeholders(raw, profile)).expanduser()) for raw in entry.require_paths)
        for entry in resolved.services if entry.require_paths
    }


def load_profile(path: Path, *, export_env: bool = True) -> PlatformProfile:
    """Load a required current profile without retaining or falling back to old data."""
    codec = _CODECS.get(path.suffix.lower())
    if codec is None:
        raise ManifestError("Expected a .yaml, .yml, .json, or .toml profile.")
    try:
        profile = SnapshotLoader(ResourceSpec(path=path, codec=codec, schema=PlatformProfile)).load().value
    except ManifestError as exc:
        # Some parser errors include input excerpts; service declarations may be private.
        if isinstance(exc.__cause__, ValidationError):
            known = PlatformProfile.model_fields
            fields = {err["loc"][0] for err in exc.__cause__.errors(include_input=False)
                      if err["loc"] and err["loc"][0] in known}
            hint = f" Check: {', '.join(sorted(fields))}." if fields else " Check root fields and declarations."
            raise ManifestError(f"Profile schema validation failed.{hint}") from None
        if exc.__cause__ is not None and not isinstance(exc.__cause__, OSError):
            raise ManifestError(f"Malformed {codec.upper()} profile.") from None
        raise
    resolved_path = path.expanduser().absolute()
    resolved_plugins = [spec.resolved(resolved_path.parent) for spec in profile.plugins]
    profile = profile.model_copy(update={
        "machine": profile.machine.resolved(resolved_path.parent),
        "plugins": resolved_plugins,
        "profile_path": str(resolved_path),
    })
    if "host" not in profile.model_fields_set:
        # Load host settings before service template expansion so `{anchor}` resolves from `<host_dir>/host.yaml`.
        loaded = settings_for_profile(profile)
        if loaded is not None:
            profile = profile.model_copy(update={"host": loaded[0]})
    if profile.console_script_retired_roots:
        profile = profile.model_copy(
            update={"console_script_retired_roots": _expand_retired_roots(profile.console_script_retired_roots, profile)}
        )
    if profile.plugins:
        try:
            resolved = _validate_resolved_plugins(profile)
            merged_svcs, merged_mods = effective_services(profile, resolved=resolved)
        except (OSError, ValueError) as exc:
            raise ManifestError(f"Plugin resolution failed: {exc}") from None
        profile = profile.model_copy(update={
            "services": merged_svcs,
            "service_modules": merged_mods,
        })
    elif profile.services:
        profile = profile.model_copy(update={"services": _expand_service_templates(profile.services, profile)})
    if export_env:
        os.environ.update(profile_env(profile))
    return profile


def inspect_managed_packages(
    kind: str, prefix: Path, *, runner: RunnerFn | None = None, binary: Path | None = None, strict: bool = False,
) -> set[str]:
    """Inspect installed managed ``npm`` or ``cargo`` package names with shared parsing and validation."""
    spec = _MANAGERS[kind]
    if kind == "npm":
        if not strict and binary is not None and runner is not None and os.access(binary, os.X_OK):
            result = runner([str(binary), "--prefix", str(prefix), "ls", "-g", "--depth=0", "--parseable"])
            if result.stdout.strip():
                return {name for line in result.stdout.decode("utf-8", errors="replace").splitlines()[1:]
                        if (name := line.rpartition("/node_modules/")[2])}
        return _npm_packages(prefix if strict else prefix / "lib" / "node_modules", spec, strict=strict)
    if kind == "cargo" and not strict:
        if binary is None or runner is None or not os.access(binary, os.X_OK) or not prefix.is_dir():
            return set()
        result = runner([str(binary), "install", "--root", str(prefix), "--list"])
        return _installed("cargo", spec, result.stdout, strict=False) if (not result.timed_out and result.returncode == 0) else set()
    raise ValueError(f"Unsupported managed package kind: {kind!r}.")


def _npm_packages(root: Path, spec: _Manager, scope: str = "", *, strict: bool = True) -> set[str]:
    try:
        entries = os.scandir(root)
    except FileNotFoundError:
        return set()
    names = set()
    with entries:
        for entry in entries:
            if entry.name.startswith(".") or not entry.is_dir():
                continue
            if not scope and entry.name.startswith("@"):
                names.update(_npm_packages(Path(entry.path), spec, f"{entry.name}/", strict=strict))
                continue
            manifest = Path(entry.path) / "package.json"
            if not strict:
                if manifest.is_file():
                    names.add(f"{scope}{entry.name}")
                continue
            try:
                doc = json.loads(manifest.read_bytes())
            except FileNotFoundError:
                continue
            if not isinstance(doc, dict) or not isinstance(doc.get("name"), str) or not doc["name"]:
                raise ValueError("Invalid npm package manifest.")
            names.add(_package(spec, f"{scope}{entry.name}"))
    return names


def _installed(manager: str, spec: _Manager, stdout: bytes, *, strict: bool = True) -> set[str]:
    text = stdout.decode("utf-8", errors="strict" if strict else "replace")
    if manager == "uv" and text.strip() == "No tools installed":
        return set()
    pattern = {"uv": r"(\S+) v\S+", "cargo": r"(\S+) v\S+(?: \(.+\))?:"}.get(manager)
    names = set()
    for line in text.splitlines():
        if not line.strip() or (names and ((manager == "cargo" and line[0].isspace()) or (manager == "uv" and line.startswith("- ")))):
            continue
        match = re.fullmatch(pattern, line) if pattern else None
        if pattern and not match:
            if not strict:
                continue
            raise ValueError("Invalid package inventory line.")
        candidate = match[1] if match else line
        names.add(_package(spec, candidate) if strict else candidate)
    return names


class PackageListAdapter:
    """Reconcile installed names, not dependency graphs or version pins."""

    def __init__(
        self, manager: str, *, runner: RunnerFn | None = None, managed_packages: Iterable[str] = (),
        npm_root: Path | None = None, npm_prefix: Path | None = None,
    ) -> None:
        if manager not in _MANAGERS:
            raise ValueError("Unsupported package manager.")
        self.name = f"packages:{manager}"
        self._manager = manager
        self._spec = _MANAGERS[manager]
        self._runner = run_argv if runner is None else runner
        self._npm_root = npm_root
        self._npm_prefix = npm_prefix
        self._owned = frozenset(_package(self._spec, name) for name in managed_packages)
        self._removed: set[str] = set()

    def _run(self, *args: str) -> bytes:
        argv = [self._manager, *args]
        if self._manager == "npm":
            # The managed npm (fnm link) installs into the user prefix, never Homebrew's.
            argv = [str(Path.home() / ".local" / "bin" / "npm"), "--prefix", str(self._resolve_npm_prefix()), *args]
        elif self._manager == "cargo":
            # Same roots as the rust phase: crates under ~/.local/share/rust/cargo, rustup's proxies there too.
            rust = Path.home().joinpath(*RUST_ROOT_PARTS)
            argv = ["/usr/bin/env", f"CARGO_HOME={rust / 'cargo'}", f"RUSTUP_HOME={rust / 'rustup'}",
                    str(Path.home() / ".local" / "bin" / "cargo"), args[0], "--root", str(rust / "cargo"), *args[1:]]
        result = self._runner(argv)
        if result.timed_out:
            raise RuntimeError(f"{self.name} {args[0]} timed out.")
        if result.returncode != 0:
            raise RuntimeError(f"{self.name} {args[0]} failed (exit {result.returncode}).")
        return result.stdout

    def _resolve_npm_prefix(self) -> Path:
        if self._npm_prefix is not None:
            return self._npm_prefix
        prefix = os.environ.get("npm_config_prefix") or os.environ.get("NPM_CONFIG_PREFIX")
        if prefix:
            return Path(prefix).expanduser()
        return Path.home().joinpath(*NODE_ROOT_PARTS, "npm-global")

    def _resolve_npm_root(self) -> Path:
        return self._resolve_npm_prefix() / "lib" / "node_modules"

    def inspect(self) -> list[ResourceItem]:
        """List installed packages, marking only explicitly owned names as managed."""
        try:
            if self._manager == "npm":
                names = _npm_packages(self._npm_root or self._resolve_npm_root(), self._spec)
            else:
                names = _installed(self._manager, self._spec, self._run(*self._spec.list_args))
        except ValueError:
            raise RuntimeError(f"{self.name} returned an invalid inventory.") from None
        return [ResourceItem(id=name, desired_state=_PRESENT, managed=name in self._owned) for name in sorted(names)]

    def apply_action(self, action: PlanAction) -> None:
        """Execute one planned operation; reject mutation outside the ownership set."""
        if action.op == "noop":
            return
        name = _package(self._spec, action.id)
        if name not in self._owned:
            raise PermissionError(f"Package {name!r} is not managed by {self.name}.")
        # Reconciler only emits a remove when allow_prune and observed ownership both hold.
        if action.op == "remove":
            self._run(*self._spec.remove_args, "--", name)
            self._removed.add(name)
        else:
            self._run(*self._spec.install_args, "--", name)
            self._removed.discard(name)

    def verify(self, desired: Sequence[ResourceItem]) -> bool:
        """Require observed presence of every managed desired name and absence of removed names."""
        installed = {item.id for item in self.inspect()}
        wanted = {item.id for item in desired if item.managed}
        return wanted <= installed and not installed.intersection(self._removed)


def declared_formulae(profile: PlatformProfile, *, resolved: Any | None = None) -> list[str] | None:
    """Formulae of `<packages_dir>/homebrew.toml` merged with active plugin `brew_formulae`."""
    from mpcli.brew import DECLARATION_FILE, HomebrewDeclaration
    from mpcli.machine import load_declaration

    packages_dir = profile.machine.packages_dir
    user_formulae: list[str] | None = None
    if packages_dir and (Path(packages_dir) / DECLARATION_FILE).is_file():
        declaration = load_declaration(Path(packages_dir) / DECLARATION_FILE, HomebrewDeclaration).value
        user_formulae = declaration.names("brew")
    plugin_formulae = (resolved if resolved is not None else resolve_profile_plugins(profile)).requires.brew_formulae
    if user_formulae is None and not plugin_formulae:
        return None
    return list(dict.fromkeys([
        *(normalize_brew_formula(name) for name in (user_formulae or ())),
        *(normalize_brew_formula(name) for name in plugin_formulae),
    ]))


def active_packages(
    profile: PlatformProfile, manager: str, *, resolved: Any | None = None, formulae_override: list[str] | None = ...,  # type: ignore[assignment]
) -> list[str]:
    """Declared names for one manager after module gating, deduplicated with active plugins."""
    enabled = {None, *profile.enabled_modules}
    if profile.package_modules.get(manager) not in enabled:
        return []
    resolved_plugins = resolved if resolved is not None else resolve_profile_plugins(profile)
    plugin_req = resolved_plugins.requires
    if manager == "brew":
        formulae = declared_formulae(profile, resolved=resolved_plugins) if formulae_override is ... else formulae_override
        base_names = profile.packages.get("brew", [])
        has_toml = bool(profile.machine.packages_dir and (Path(profile.machine.packages_dir) / "homebrew.toml").is_file())
        names = (formulae if has_toml else list(dict.fromkeys([*base_names, *formulae]))) if formulae is not None else list(base_names)
    elif manager in ("npm", "cargo"):
        names = list(dict.fromkeys([*profile.packages.get(manager, []), *getattr(plugin_req, manager)]))
    else:
        names = list(profile.packages.get(manager, []))
    return [name for name in names if profile.package_modules.get(f"{manager}:{name}") in enabled]


def build_adapters(
    profile: PlatformProfile, *, runner: RunnerFn | None = None, plist_dir: Path | None = None, include_packages: bool = True,
) -> list[tuple[ResourceAdapter, list[ResourceItem]]]:
    """Construct adapters per launchd domain and plist dir after module filtering; no probes or writes."""
    enabled = {None, *profile.enabled_modules}
    user_env = profile_env(profile)
    services: dict[tuple[str, Path], list[ResourceItem]] = {}
    for spec in profile.services:
        if profile.service_modules.get(spec.label) not in enabled:
            continue
        default_dir = DEFAULT_DAEMON_DIR if spec.domain == "system" else Path(profile.state_dir).expanduser() / "launchd"
        target = (plist_dir if plist_dir is not None else Path(spec.plist_dir or default_dir).expanduser()).resolve()
        updates: dict[str, Any] = {"plist_dir": str(target)}
        if spec.domain == "gui":
            updates["environment_variables"] = {**user_env, **spec.environment_variables}
        services.setdefault((spec.domain, target), []).append(ResourceItem(id=spec.label, desired_state=spec.model_copy(update=updates)))
    anchors = [str(profile.host.anchor.executable)]
    probe = default_dependents_probe(run_argv if runner is None else runner)
    pairs: list[tuple[ResourceAdapter, list[ResourceItem]]] = [
        (LaunchdAdapter(target, runner=runner, domain=domain, managed_labels=[item.id for item in items],
                        anchor_executables=anchors, dependents_probe=probe), items)
        for (domain, target), items in services.items()
    ]
    if not include_packages:
        return pairs
    resolved = resolve_profile_plugins(profile)
    brew_formulae = declared_formulae(profile, resolved=resolved)
    managers = set(profile.packages) | ({"brew"} if brew_formulae is not None else set()) | (
        {"npm"} if resolved.requires.npm else set()
    ) | ({"cargo"} if resolved.requires.cargo else set())
    for manager in sorted(managers):
        active = active_packages(profile, manager, resolved=resolved, formulae_override=brew_formulae)
        if active:
            pairs.append((PackageListAdapter(manager, runner=runner, managed_packages=active),
                          [ResourceItem(id=name, desired_state=_PRESENT) for name in active]))
    return pairs
