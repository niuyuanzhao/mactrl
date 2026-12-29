"""Generic config-driven external plugin protocol and multi-manager composition for `macctl`.

External tools are declared purely in the user's profile (`plugins`, `external_phases`,
`external_commands`, `external_inventory`) or discovered via `<bin> --wrapper-manifest`.
Loading a plugin merges (deduplicated in memory, without mutating base user files) its
dependencies across Homebrew, Python (`uv`), npm, and Cargo alongside its phases, commands,
and inventory providers. Nothing in `mpcli` hardcodes external product names or imports.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
import graphlib
import heapq
import importlib.metadata as importlib_metadata
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
import tomllib
from typing import Any, Literal, TypeVar

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator
import yaml

from mpcore.fs import ensure_local, file_lock, remove_path_safe, stat_passive, write_file_locked
from mpcore.launchd import ServiceSpec
from mpcore.paths import brew_prefix, cache_dir as core_cache_dir, plugin_cache_dir, profile_env_vars, state_dir as core_state_dir
from mpcore.plugin_manifest import SourceObservation, SourceRoots, expand_templates, observe_plugin_source
from mpcore.resource import CasConflictError, ResourceSpec, ResourceStore
from mpcli.phases import PhaseKind, PhaseResult, PhaseSpec, coerce_result
from mpcli.runner import Runner, describe_failure, succeeded, system_runner

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_BREW_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+@/-]*")
_NPM_NAME_RE = re.compile(r"(?:@[\w-][\w.-]*/)?[\w][\w.-]*", flags=re.ASCII)
_CARGO_NAME_RE = re.compile(r"[\w][\w-]*", flags=re.ASCII)
_PLACEHOLDER_RE = re.compile(r"\{([a-z0-9_.:-]+)\}")
_GITHUB_SOURCE_RE = re.compile(
    r"^github:([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)(?:@([A-Za-z0-9._/-]+))?(?:#([A-Za-z0-9._/-]+))?$"
)
_KIND_ALIASES: dict[str, PhaseKind] = {"check": "probe"}
_VALID_KINDS: frozenset[str] = frozenset({"gate", "step", "probe", "cleanup", "client"})
PluginStatus = Literal["active", "inactive", "uncached"]
OWNERSHIP_FILE = "ownership.json"
DECLARED_MCP_FILE = "claude-declared-mcp.json"
DEFAULT_MACTRL_VERSION = "0.2.0"
DEFAULT_CORE_VERSION = "0.2.0"


def _validate_identifier(value: str, label: str) -> str:
    if not _NAME_RE.fullmatch(value):
        raise ValueError(f"{label} must be a plain identifier (letters, digits, '.', '_', '-').")
    return value


def _validate_argv(value: list[str], *, allow_empty: bool = False) -> list[str]:
    if not allow_empty and not value:
        raise ValueError("argv must contain at least one element (the executable).")
    if any(not isinstance(item, str) or not item or "\0" in item for item in value):
        raise ValueError("argv entries must be nonempty strings without NUL bytes.")
    return value


def _validate_env(value: dict[str, str]) -> dict[str, str]:
    for key, val in value.items():
        if not key or "\0" in key or "=" in key or "\0" in val:
            raise ValueError(f"Invalid environment entry {key!r}.")
    return value


def normalize_brew_formula(name: str) -> str:
    """Canonicalize a Homebrew formula name, stripping a redundant `homebrew/core/` prefix."""
    cleaned = name.strip()
    if cleaned.startswith("homebrew/core/"):
        return cleaned.removeprefix("homebrew/core/")
    return cleaned


def normalize_brew_cask(name: str) -> str:
    """Canonicalize a Homebrew cask name, stripping `homebrew/cask/` while keeping third-party taps."""
    cleaned = name.strip()
    if cleaned.startswith("homebrew/cask/"):
        return cleaned.removeprefix("homebrew/cask/")
    return cleaned


def normalize_brew_tap(name: str) -> str:
    """Canonicalize a Homebrew tap name (`owner/repo`)."""
    return name.strip()


def _strip_req_comment(raw: str) -> str:
    text = raw.strip()
    if not text or text.startswith("#"):
        return ""
    # Strip trailing inline comment preceded by whitespace (keeps URL fragments intact if attached).
    if " #" in text:
        text = text.split(" #", 1)[0].strip()
    elif "\t#" in text:
        text = text.split("\t#", 1)[0].strip()
    return text


def _format_requirement(
    name: str,
    extras: set[str],
    specifier: SpecifierSet,
    url: str | None,
    marker: str | None,
) -> str:
    extras_part = f"[{','.join(sorted(extras))}]" if extras else ""
    if url is not None:
        base = f"{name}{extras_part} @ {url}"
    else:
        spec_part = str(specifier)
        base = f"{name}{extras_part}{spec_part}"
    return f"{base} ; {marker}" if marker else base


def merge_python_requirements(base_lines: Sequence[str], extra_lines: Sequence[str]) -> list[str]:
    """Merge and deduplicate PEP 508 Python requirement lines across user and plugin declarations.

    Entries targeting the same `(canonical_name, marker)` union extras and intersect version
    specifiers; a direct URL supersedes bare version specifiers while conflicting direct URLs
    for the same package fail loudly with `ValueError`. Option lines (`-...`) are preserved
    verbatim and deduplicated in order.
    """
    order: list[tuple[str, Any]] = []
    options_seen: set[str] = set()
    grouped: dict[tuple[str, str | None], dict[str, Any]] = {}

    for raw in (*base_lines, *extra_lines):
        cleaned = _strip_req_comment(raw)
        if not cleaned:
            continue
        if cleaned.startswith("-"):
            if cleaned not in options_seen:
                options_seen.add(cleaned)
                order.append(("opt", cleaned))
            continue
        try:
            req = Requirement(cleaned)
        except InvalidRequirement as exc:
            raise ValueError(f"Invalid Python requirement {cleaned!r}: {exc}") from None
        canon = canonicalize_name(req.name)
        marker_str = str(req.marker) if req.marker is not None else None
        key = (canon, marker_str)
        existing = grouped.get(key)
        if existing is None:
            grouped[key] = {
                "name": canon,
                "extras": set(req.extras),
                "specifier": SpecifierSet(str(req.specifier)),
                "url": req.url,
                "marker": marker_str,
            }
            order.append(("req", key))
            continue
        existing["extras"].update(req.extras)
        if req.url is not None:
            if existing["url"] is not None and existing["url"] != req.url:
                raise ValueError(
                    f"Conflicting direct URLs for Python package {canon!r}: "
                    f"{existing['url']!r} vs {req.url!r}."
                )
            existing["url"] = req.url
        else:
            existing["specifier"] = existing["specifier"] & SpecifierSet(str(req.specifier))

    merged: list[str] = []
    for kind, token in order:
        if kind == "opt":
            merged.append(token)
        else:
            entry = grouped[token]
            merged.append(
                _format_requirement(
                    entry["name"],
                    entry["extras"],
                    entry["specifier"],
                    entry["url"],
                    entry["marker"],
                )
            )
    return merged


def merge_python_overrides(base_lines: Sequence[str], plugin_lines: Sequence[str]) -> list[str]:
    """Merge Python override lines: user overrides take precedence per package; plugin overrides deduplicate."""
    base_merged = merge_python_requirements(base_lines, ())
    user_packages: set[str] = set()
    for line in base_merged:
        if line.startswith("-"):
            continue
        user_packages.add(canonicalize_name(Requirement(line).name))
    remaining_plugin: list[str] = []
    for raw in plugin_lines:
        cleaned = _strip_req_comment(raw)
        if not cleaned:
            continue
        if cleaned.startswith("-"):
            remaining_plugin.append(cleaned)
            continue
        try:
            canon = canonicalize_name(Requirement(cleaned).name)
        except InvalidRequirement as exc:
            raise ValueError(f"Invalid Python override {cleaned!r}: {exc}") from None
        if canon not in user_packages:
            remaining_plugin.append(cleaned)
    plugin_merged = merge_python_requirements((), remaining_plugin)
    return [*base_merged, *[line for line in plugin_merged if line not in set(base_merged)]]


def merge_python_checks(base_lines: Sequence[str], plugin_lines: Sequence[str]) -> list[str]:
    """Deduplicate Python import-check snippets while preserving order and inline `#` tokens."""
    seen: set[str] = set()
    merged: list[str] = []
    for raw in (*base_lines, *plugin_lines):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped not in seen:
            seen.add(stripped)
            merged.append(stripped)
    return merged


def _normalize_phase_anchors(value: Any, *, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        raw_items: Sequence[Any] = (value,)
    elif isinstance(value, (list, tuple)):
        raw_items = value
    else:
        raise ValueError(f"Phase '{field_name}' must be a string, list of strings, or null.")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, str) or not item.strip() or "\0" in item:
            raise ValueError(f"Phase '{field_name}' entries must be nonempty strings without NUL bytes.")
        anchor = item.strip()
        if anchor not in seen:
            seen.add(anchor)
            cleaned.append(anchor)
    return tuple(cleaned)


class _ExecutableSpec(BaseModel):
    """Shared frozen declaration base for profile/plugin executable hooks (argv + when_installed probe)."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    argv: list[str]
    when_installed: str | None = None

    @field_validator("argv")
    @classmethod
    def _argv(cls, value: list[str]) -> list[str]:
        return _validate_argv(value)

    @field_validator("when_installed")
    @classmethod
    def _when_installed(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or "\0" in value):
            raise ValueError("when_installed must be nonempty and contain no NUL bytes.")
        return value


class _EnvExecutableSpec(_ExecutableSpec):
    """Executable hook base that also carries validated environment variables."""

    env: dict[str, str] = Field(default_factory=dict)

    @field_validator("env")
    @classmethod
    def _env(cls, value: dict[str, str]) -> dict[str, str]:
        return _validate_env(value)


class ExternalPhaseSpec(_EnvExecutableSpec):
    """Profile-declared external sync phase invoked as a subprocess."""

    name: str
    kind: PhaseKind = "step"
    title: str = ""
    after: tuple[str, ...] = ()
    before: tuple[str, ...] = ()
    dry_run_args: list[str] = Field(default_factory=lambda: ["--dry-run"])
    json_args: list[str] = Field(default_factory=lambda: ["--json"])
    optional: bool = True
    timeout_s: float = Field(default=1800.0, gt=0)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return _validate_identifier(value, "Phase name")

    @field_validator("dry_run_args", "json_args")
    @classmethod
    def _flag_args(cls, value: list[str]) -> list[str]:
        return _validate_argv(value, allow_empty=True)

    @field_validator("after", "before", mode="before")
    @classmethod
    def _phase_anchors(cls, value: Any, info: ValidationInfo) -> tuple[str, ...]:
        return _normalize_phase_anchors(value, field_name=info.field_name)

    @model_validator(mode="after")
    def _anchors(self) -> ExternalPhaseSpec:
        if self.name in self.after:
            raise ValueError(f"Phase {self.name!r} cannot be ordered after itself.")
        if self.name in self.before:
            raise ValueError(f"Phase {self.name!r} cannot be ordered before itself.")
        both = sorted(set(self.after) & set(self.before))
        if both:
            raise ValueError(
                f"Phase {self.name!r} cannot be ordered both after and before: {', '.join(both)}."
            )
        return self


class ExternalCommandSpec(_EnvExecutableSpec):
    """Profile-declared external CLI command forwarded through `mactrl update <name>` or `mactrl run <name>`."""

    description: str = ""
    completion_argv: list[str] | None = None
    subcommand_completion_argv: dict[str, list[str]] = Field(default_factory=dict)

    @field_validator("completion_argv")
    @classmethod
    def _completion_argv(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else _validate_argv(value)

    @field_validator("subcommand_completion_argv")
    @classmethod
    def _subcommand_completion_argv(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        return {key: _validate_argv(argv) for key, argv in value.items()}


class ExternalInventorySpec(_ExecutableSpec):
    """Profile-declared external inventory provider returning JSON sections for `macctl list`."""

    name: str

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return _validate_identifier(value, "Inventory name")


class PluginRequiresSpec(BaseModel):
    """Multi-package-manager requirements declared by a plugin and merged deduplicated in memory."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    mactrl: str | None = None
    core: str | None = None
    plugins: list[str] = Field(default_factory=list)
    brew_taps: list[str] = Field(default_factory=list)
    brew_formulae: list[str] = Field(default_factory=list)
    brew_casks: list[str] = Field(default_factory=list)
    brew_trusted: list[str] = Field(default_factory=list)
    brew_restart_service: list[str] = Field(default_factory=list)
    python: list[str] = Field(default_factory=list)
    python_overrides: list[str] = Field(default_factory=list)
    python_checks: list[str] = Field(default_factory=list)
    npm: list[str] = Field(default_factory=list)
    cargo: list[str] = Field(default_factory=list)

    @field_validator("mactrl", "core")
    @classmethod
    def _abi_specifier(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            SpecifierSet(cleaned)
        except InvalidSpecifier as exc:
            raise ValueError(f"Invalid PEP 440 version specifier {value!r}: {exc}") from None
        return cleaned

    @field_validator("plugins")
    @classmethod
    def _plugin_names(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        for raw in value:
            cleaned = raw.strip()
            _validate_identifier(cleaned, "Required plugin name")
            if cleaned not in out:
                out.append(cleaned)
        return out

    @field_validator("brew_taps", "brew_formulae", "brew_casks", "brew_trusted", "brew_restart_service")
    @classmethod
    def _brew_names(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        for raw in value:
            cleaned = raw.strip()
            if not cleaned or "\0" in cleaned or "\n" in cleaned or not _BREW_NAME_RE.fullmatch(cleaned):
                raise ValueError(f"Invalid Homebrew dependency name: {raw!r}.")
            out.append(cleaned)
        return out

    @field_validator("python", "python_overrides")
    @classmethod
    def _python_specs(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        for raw in value:
            cleaned = raw.strip()
            if not cleaned or "\0" in cleaned or "\n" in cleaned:
                raise ValueError(f"Invalid Python dependency entry: {raw!r}.")
            if not cleaned.startswith("-"):
                try:
                    Requirement(cleaned)
                except InvalidRequirement as exc:
                    raise ValueError(f"Invalid PEP 508 Python dependency {raw!r}: {exc}") from None
            out.append(cleaned)
        return out

    @field_validator("python_checks")
    @classmethod
    def _python_checks(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        for raw in value:
            cleaned = raw.strip()
            if not cleaned or "\0" in cleaned or "\n" in cleaned:
                raise ValueError(f"Invalid Python import check entry: {raw!r}.")
            out.append(cleaned)
        return out

    @field_validator("npm")
    @classmethod
    def _npm_names(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        for raw in value:
            cleaned = raw.strip()
            if not cleaned or not _NPM_NAME_RE.fullmatch(cleaned):
                raise ValueError(f"Invalid npm dependency name: {raw!r}.")
            out.append(cleaned)
        return out

    @field_validator("cargo")
    @classmethod
    def _cargo_names(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        for raw in value:
            cleaned = raw.strip()
            if not cleaned or not _CARGO_NAME_RE.fullmatch(cleaned):
                raise ValueError(f"Invalid Cargo crate name: {raw!r}.")
            out.append(cleaned)
        return out

    def is_empty(self) -> bool:
        """True when the specification declares no requirements across any package manager."""
        manager_fields = (
            "brew_taps", "brew_formulae", "brew_casks", "brew_trusted", "brew_restart_service",
            "python", "python_overrides", "python_checks", "npm", "cargo",
        )
        return not any(getattr(self, name) for name in manager_fields)


class PluginLoadSpec(BaseModel):
    """One `plugins:` entry in a profile: single `source:` (`path:`, `github:`, `pypi:`), `manifest:`, or inline."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    name: str | None = None
    source: str | None = None
    manifest: str | None = None
    enabled: bool = True
    module: str | None = None
    requires: PluginRequiresSpec = Field(default_factory=PluginRequiresSpec)
    phases: list[ExternalPhaseSpec] = Field(default_factory=list)
    commands: dict[str, ExternalCommandSpec] = Field(default_factory=dict)
    inventory: list[ExternalInventorySpec] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    vars: dict[str, str] = Field(default_factory=dict)
    python_source: str | dict[str, str] | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, value: str | None) -> str | None:
        return None if value is None else _validate_identifier(value, "Plugin name")

    @field_validator("source")
    @classmethod
    def _source(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned or "\0" in cleaned or "\n" in cleaned:
            raise ValueError("Plugin source must be nonempty and contain no NUL or newline bytes.")
        if cleaned.startswith("path:"):
            if not cleaned[5:].strip():
                raise ValueError("path: plugin source requires a directory path.")
            return cleaned
        if cleaned.startswith("github:"):
            match = _GITHUB_SOURCE_RE.fullmatch(cleaned)
            if not match or ".." in cleaned:
                raise ValueError("github: plugin source must match 'github:<owner>/<repo>[@<ref>][#<subdir>]'.")
            subdir = match.group(4)
            if subdir is not None and (subdir.startswith("/") or subdir.endswith("/") or "//" in subdir):
                raise ValueError("github: plugin source subdirectory must be a normalized relative path.")
            return cleaned
        if cleaned.startswith("pypi:"):
            spec = cleaned[5:].strip()
            if not spec:
                raise ValueError("pypi: plugin source requires a PEP 508 package specifier.")
            try:
                Requirement(spec)
            except InvalidRequirement as exc:
                raise ValueError(f"Invalid pypi: plugin source {spec!r}: {exc}") from None
            return f"pypi:{spec}"
        raise ValueError("Plugin source must start with 'path:', 'github:', or 'pypi:'.")

    @field_validator("manifest", "module")
    @classmethod
    def _nonempty_str(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or "\0" in value):
            raise ValueError("Value must be nonempty and contain no NUL bytes.")
        return value

    @field_validator("commands")
    @classmethod
    def _command_names(cls, value: dict[str, ExternalCommandSpec]) -> dict[str, ExternalCommandSpec]:
        for name in value:
            _validate_identifier(name, "Plugin command name")
        return value

    @field_validator("env")
    @classmethod
    def _env(cls, value: dict[str, str]) -> dict[str, str]:
        return _validate_env(value)

    @field_validator("vars")
    @classmethod
    def _vars(cls, value: dict[str, str]) -> dict[str, str]:
        for key, val in value.items():
            if not re.fullmatch(r"[a-z0-9_]+", key) or "\0" in val:
                raise ValueError(f"Invalid plugin variable {key!r}.")
        return value

    @field_validator("python_source")
    @classmethod
    def _python_source(cls, value: str | dict[str, str] | None) -> str | dict[str, str] | None:
        if value is None:
            return None
        if isinstance(value, str):
            if not value.strip() or "\0" in value or "\n" in value:
                raise ValueError("python_source must be a nonempty URL or path string.")
            return value.strip()
        cleaned: dict[str, str] = {}
        for key, val in value.items():
            if not key.strip() or not val.strip() or "\0" in key or "\0" in val or "\n" in val:
                raise ValueError(f"Invalid python_source mapping entry {key!r}.")
            cleaned[canonicalize_name(key.strip())] = val.strip()
        return cleaned

    @model_validator(mode="after")
    def _require_identity(self) -> PluginLoadSpec:
        if self.name is None and self.manifest is None and self.source is None:
            raise ValueError("A plugin entry must specify 'source', 'manifest', or 'name'.")
        return self

    def resolved(self, base: Path) -> PluginLoadSpec:
        """Anchor relative `manifest` and `source: path:...` paths against `base` (the profile directory)."""
        updates: dict[str, Any] = {}
        if self.manifest is not None:
            path = Path(self.manifest).expanduser()
            updates["manifest"] = str(path if path.is_absolute() else (base / path).resolve())
        if self.source is not None and self.source.startswith("path:"):
            raw_dir = self.source[5:].strip()
            path = Path(raw_dir).expanduser()
            anchored = path if path.is_absolute() else (base / path).resolve()
            updates["source"] = f"path:{anchored}"
        return self.model_copy(update=updates) if updates else self


class PluginServiceSpec(BaseModel):
    """One LaunchAgent or LaunchDaemon owned by a v2 plugin manifest."""

    model_config = ConfigDict(frozen=True)

    spec: ServiceSpec
    owner: str
    module: str | None = None
    anchored: bool = False
    require_paths: tuple[str, ...] = ()


class LoadedPlugin(BaseModel):
    """One resolved plugin entry (active, inactive, or uncached) with its effective requirements and hooks."""

    model_config = ConfigDict(frozen=True)

    name: str
    slug: str = ""
    active: bool
    status: PluginStatus = "active"
    source: str
    module: str | None = None
    plugin_dir: str | None = None
    cache_dir: str | None = None
    requires: PluginRequiresSpec = Field(default_factory=PluginRequiresSpec)
    phases: tuple[ExternalPhaseSpec, ...] = ()
    commands: dict[str, ExternalCommandSpec] = Field(default_factory=dict)
    inventory: tuple[ExternalInventorySpec, ...] = ()
    services: tuple[PluginServiceSpec, ...] = ()
    mcp_servers: dict[str, dict[str, Any]] = Field(default_factory=dict)
    claude_settings_fragment: dict[str, Any] = Field(default_factory=dict)
    uninstall: tuple[tuple[str, ...], ...] = ()
    required_plugins: tuple[str, ...] = ()
    vars: dict[str, str] = Field(default_factory=dict)


class ResolvedPlugins(BaseModel):
    """Deduplicated in-memory union of all active plugins plus direct profile `external_*` entries."""

    model_config = ConfigDict(frozen=True)

    plugins: tuple[LoadedPlugin, ...] = ()
    requires: PluginRequiresSpec = Field(default_factory=PluginRequiresSpec)
    phases: tuple[ExternalPhaseSpec, ...] = ()
    commands: dict[str, ExternalCommandSpec] = Field(default_factory=dict)
    inventory: tuple[ExternalInventorySpec, ...] = ()
    services: tuple[PluginServiceSpec, ...] = ()
    mcp_servers: dict[str, dict[str, Any]] = Field(default_factory=dict)
    mcp_owners: dict[str, str] = Field(default_factory=dict)
    claude_settings_fragments: dict[str, dict[str, Any]] = Field(default_factory=dict)
    uninstall_by_plugin: dict[str, tuple[tuple[str, ...], ...]] = Field(default_factory=dict)
    missing_plugin_deps: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    phase_sources: dict[str, str] = Field(default_factory=dict)
    sources_by_item: dict[str, dict[str, tuple[str, ...]]] = Field(default_factory=dict)
    plugin_dirs: dict[str, str] = Field(default_factory=dict)


_SYSTEM_BIN_DIRS = frozenset({
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
    "/usr/local/bin",
    "/usr/local/sbin",
})


def effective_search_path(base_path: str | None = None) -> str:
    """Build PATH with `MACTRL_LOCAL_BIN`, the active interpreter bin dir, `~/.local/bin`, and Homebrew `bin`."""
    home = Path.home()
    local_bin = str(home / ".local" / "bin")
    prefix = brew_prefix()
    brew_bin, brew_sbin = str(prefix / "bin"), str(prefix / "sbin")
    existing = os.environ.get("PATH", "") if base_path is None else base_path
    explicit_local = (os.environ.get("MACTRL_LOCAL_BIN") or "").strip()
    candidates: list[str] = []
    if explicit_local:
        candidates.append(str(Path(explicit_local).expanduser()))
    exe_dir = Path(sys.executable).parent if sys.executable else None
    if exe_dir is not None and exe_dir.is_dir():
        exe_str = str(exe_dir)
        is_foreign_dot_local = ".local" in exe_dir.parts and not exe_dir.is_relative_to(home)
        if (
            exe_str not in _SYSTEM_BIN_DIRS
            and exe_str not in (brew_bin, brew_sbin)
            and not is_foreign_dot_local
        ):
            candidates.append(exe_str)
    candidates.extend((local_bin, brew_bin, brew_sbin, *existing.split(os.pathsep)))
    parts: list[str] = []
    for entry in candidates:
        if entry and entry not in parts:
            parts.append(entry)
    return os.pathsep.join(parts)


def _profile_path_str(profile: Any) -> str:
    explicit = getattr(profile, "profile_path", None)
    if explicit:
        return str(Path(explicit).expanduser().absolute())
    env_val = os.environ.get("MACTRL_PROFILE") or os.environ.get("MACCTL_PROFILE")
    if env_val:
        return str(Path(env_val).expanduser().absolute())
    return ""


def _profile_anchor_executable(profile: Any, home: Path) -> str:
    host = getattr(profile, "host", None)
    anchor = getattr(host, "anchor", None) if host is not None else None
    exe = getattr(anchor, "executable", None) if anchor is not None else None
    if exe:
        return str(Path(str(exe)).expanduser())
    return str(home / "Applications" / "Workspace Host.app" / "Contents" / "MacOS" / "workspace-host")


def resolve_source_dir(profile: Any = None, *, env: Mapping[str, str] | None = None) -> Path | None:
    """Resolve the monorepo source tree (`MACTRL_SOURCE_DIR`, `profile.source_dir`, `<cache_dir>/plugins/*`, or `<cache_dir>/source/*`)."""
    source_env = os.environ if env is None else env
    raw_env = (source_env.get("MACTRL_SOURCE_DIR") or "").strip()
    if raw_env:
        candidate = Path(raw_env).expanduser().resolve()
        if candidate.is_dir():
            return candidate
    if profile is not None:
        raw_profile = getattr(profile, "source_dir", None)
        if raw_profile and str(raw_profile).strip():
            path = Path(str(raw_profile)).expanduser()
            if not path.is_absolute():
                pstr = _profile_path_str(profile)
                if pstr:
                    path = Path(pstr).parent / path
            resolved = path.resolve()
            if resolved.is_dir():
                return resolved
        raw_cache = getattr(profile, "cache_dir", "") or ""
        cache_base = core_cache_dir(explicit=raw_cache or None)
        for sub in ("plugins", "source"):
            root = cache_base / sub
            if root.is_dir():
                try:
                    for entry in sorted(root.iterdir(), key=lambda p: p.name, reverse=True):
                        if entry.is_dir() and (entry / "packages" / "core" / "pyproject.toml").is_file():
                            return entry.resolve()
                except OSError:
                    pass
    return None


def _placeholders(profile: Any) -> dict[str, str]:
    home = Path.home()
    profile_str = _profile_path_str(profile)
    profile_dir = str(Path(profile_str).parent) if profile_str else ""
    state_raw = getattr(profile, "state_dir", "") or ""
    cache_raw = getattr(profile, "cache_dir", "") or ""
    state_dir = str(Path(state_raw).expanduser()) if state_raw else ""
    cache_dir = str(Path(cache_raw).expanduser()) if cache_raw else ""
    local_bin = str(home / ".local" / "bin")
    values = {
        "home": str(home),
        "local_bin": local_bin,
        "python": str(home / ".local" / "bin" / "python3"),
        "anchor": _profile_anchor_executable(profile, home),
        "brew_prefix": str(brew_prefix()),
        "profile": profile_str,
        "profile_dir": profile_dir,
        "config_dir": profile_dir,
        "state_dir": state_dir,
        "cache_dir": cache_dir,
    }
    src_dir = resolve_source_dir(profile)
    if src_dir is not None:
        values["source_dir"] = str(src_dir)
    plugin_dirs = getattr(profile, "_resolved_plugin_dirs", None)
    if isinstance(plugin_dirs, Mapping):
        for pname, pdir in plugin_dirs.items():
            values[f"plugin_dir:{pname}"] = str(pdir)
    return values


def expand_placeholders(text: str, profile: Any, *, extra_vars: Mapping[str, str] | None = None) -> str:
    """Replace `{home}`, `{local_bin}`, `{python}`, `{anchor}`, `{brew_prefix}`, `{profile_dir}`, `{config_dir}`, `{profile}`, `{state_dir}`, `{cache_dir}`, `{source_dir}`, `{plugin_dir:<name>}`, and `extra_vars`."""
    values = _placeholders(profile)
    if extra_vars:
        # Expand profile placeholders inside extra_vars values too so nested templates resolve cleanly.
        values.update(expand_templates(extra_vars, values, pattern=_PLACEHOLDER_RE))
    return expand_templates(text, values, pattern=_PLACEHOLDER_RE)


def expand_argv(argv: Sequence[str], profile: Any, *, extra_vars: Mapping[str, str] | None = None) -> list[str]:
    """Expand profile placeholders across every element of argv."""
    return [expand_placeholders(item, profile, extra_vars=extra_vars) for item in argv]


def expand_env(
    env: Mapping[str, str],
    profile: Any,
    *,
    extra_vars: Mapping[str, str] | None = None,
    plugin_dirs: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Expand profile placeholders in env values, prepend `~/.local/bin` to PATH, and inject MACTRL_* env."""
    expanded = {key: expand_placeholders(val, profile, extra_vars=extra_vars) for key, val in env.items()}
    profile_str = _profile_path_str(profile)
    if profile_str:
        expanded.setdefault("MACTRL_PROFILE", profile_str)
        expanded.setdefault("MACCTL_PROFILE", profile_str)
    base_env = profile_env_vars(
        state=getattr(profile, "state_dir", None) or None,
        cache=getattr(profile, "cache_dir", None) or None,
        profile_path=profile_str or None,
    )
    for key, val in base_env.items():
        expanded.setdefault(key, val)
    if hasattr(profile, "enabled_modules"):
        mods = [str(m).strip() for m in (getattr(profile, "enabled_modules", ()) or ()) if str(m).strip()]
        fields_set = getattr(profile, "model_fields_set", None)
        if mods or (isinstance(fields_set, set) and "enabled_modules" in fields_set):
            expanded.setdefault("MACTRL_ENABLED_MODULES", ",".join(mods))
    src_dir = resolve_source_dir(profile)
    if src_dir is not None:
        expanded.setdefault("MACTRL_SOURCE_DIR", str(src_dir))
    if "PATH" not in expanded:
        expanded["PATH"] = effective_search_path()
    return expanded


def is_binary_installed(binary: str, *, path: str | None = None) -> bool:
    """True when `binary` exists as an executable path or can be located via `shutil.which` (including `~/.local/bin`)."""
    if not binary:
        return False
    expanded = os.path.expanduser(binary)
    if "/" in expanded:
        return os.path.isfile(expanded) and os.access(expanded, os.X_OK)
    search_path = effective_search_path() if path is None else path
    return shutil.which(expanded, path=search_path) is not None


def _check_binary(when_installed: str | None, expanded_argv: Sequence[str], profile: Any) -> tuple[bool, str]:
    target = expand_placeholders(when_installed, profile) if when_installed else expanded_argv[0]
    return is_binary_installed(target), target


def _source_tree_dist_version(dist_name: str) -> str | None:
    """When executing from an editable/source checkout (`.../packages/<dir>/src/...`), read version from sibling pyproject.toml."""
    module_probe: dict[str, Path] = {}
    module_probe["mactrl"] = Path(__file__).resolve()
    try:
        import mpcore

        if mpcore.__file__:
            module_probe["mactrl-core"] = Path(mpcore.__file__).resolve()
    except ImportError:
        pass
    target_file = module_probe.get(dist_name)
    if target_file is None:
        return None
    for parent in target_file.parents[:4]:
        if parent.name == "src":
            pyproject = parent.parent / "pyproject.toml"
            if pyproject.is_file():
                meta = _read_pyproject(parent.parent)
                if meta:
                    proj = meta.get("project") or {}
                    if canonicalize_name(str(proj.get("name") or "")) == canonicalize_name(dist_name):
                        ver = str(proj.get("version") or "").strip()
                        if ver:
                            return ver
            break
    return None


def _installed_dist_version(dist_name: str, *, fallback: str) -> str:
    source_ver = _source_tree_dist_version(dist_name)
    if source_ver is not None:
        return source_ver
    try:
        return importlib_metadata.version(dist_name)
    except importlib_metadata.PackageNotFoundError:
        return fallback


def check_manifest_abi(
    manifest: Mapping[str, Any],
    *,
    label: str,
    mactrl_version: str | None = None,
    core_version: str | None = None,
) -> None:
    """Enforce PEP 440 ``requires.mactrl`` and ``requires.core`` ABI version bounds on a manifest."""
    requires = manifest.get("requires")
    if not isinstance(requires, Mapping):
        return
    plugin_name = str(manifest.get("name") or label)
    checks = (
        ("mactrl", "mactrl", mactrl_version or _installed_dist_version("mactrl", fallback=DEFAULT_MACTRL_VERSION)),
        ("core", "mactrl-core", core_version or _installed_dist_version("mactrl-core", fallback=DEFAULT_CORE_VERSION)),
    )
    for field_name, dist_name, current_raw in checks:
        raw_spec = requires.get(field_name)
        if raw_spec is None or not str(raw_spec).strip():
            continue
        spec_text = str(raw_spec).strip()
        try:
            spec = SpecifierSet(spec_text)
        except InvalidSpecifier as exc:
            raise ValueError(
                f"Invalid PEP 440 specifier for requires.{field_name} in {label}: {spec_text!r} ({exc})."
            ) from None
        try:
            current_ver = Version(current_raw)
        except InvalidVersion as exc:
            raise ValueError(f"Invalid installed {dist_name} version {current_raw!r}: {exc}.") from None
        if not spec.contains(current_ver, prereleases=True):
            raise ValueError(
                f"Plugin {plugin_name!r} ({label}) requires {dist_name} {spec_text}, "
                f"but installed {dist_name} is {current_ver}. "
                f"Upgrade mactrl or pin a compatible plugin ref."
            )


def _validate_manifest_dict(
    manifest: Any,
    *,
    label: str,
    mactrl_version: str | None = None,
    core_version: str | None = None,
) -> dict[str, Any]:
    if not isinstance(manifest, dict):
        raise ValueError(f"{label} must be a JSON/YAML object.")
    schema_version = manifest.get("schema_version")
    if schema_version not in (1, 2):
        raise ValueError(
            f"Unsupported wrapper manifest schema_version in {label}: "
            f"{schema_version!r} (expected 1 or 2)."
        )
    if not isinstance(manifest.get("name"), str) or not manifest["name"].strip():
        raise ValueError(f"{label} must declare a nonempty string 'name'.")
    for key in ("phases", "commands"):
        if key in manifest and not isinstance(manifest[key], (list, dict)):
            raise ValueError(f"{label} field {key!r} must be a list or mapping.")
    for key in ("requires", "vars", "mcp_servers", "claude_fragment", "claude_settings_fragment"):
        if key in manifest and not isinstance(manifest[key], (dict, type(None))):
            raise ValueError(f"{label} field {key!r} must be a mapping or null.")
    for key in ("services", "stacks", "uninstall"):
        if key in manifest and not isinstance(manifest[key], (list, type(None))):
            raise ValueError(f"{label} field {key!r} must be a list or null.")
    check_manifest_abi(manifest, label=label, mactrl_version=mactrl_version, core_version=core_version)
    return manifest


def _decode_structured_file(path: Path, *, materialize: bool = False) -> Any:
    resolved = path.expanduser()
    suffix = resolved.suffix.lower()
    if suffix not in (".json", ".yaml", ".yml", ".toml"):
        raise ValueError(f"Unsupported plugin manifest format {resolved.suffix!r}; expected .yaml, .yml, or .json.")
    if materialize:
        ensure_local(resolved)
    elif stat_passive(resolved).status == "dataless":
        raise OSError(f"Refusing to hydrate dataless file during passive read: {resolved}")
    text = resolved.read_text(encoding="utf-8")
    try:
        if suffix == ".json":
            return json.loads(text)
        return yaml.safe_load(text) if suffix in (".yaml", ".yml") else tomllib.loads(text)
    except (ValueError, yaml.YAMLError) as exc:
        kind = "JSON" if suffix == ".json" else ("YAML" if suffix in (".yaml", ".yml") else "TOML")
        raise ValueError(f"Invalid {kind} plugin manifest {resolved}: {exc}") from None


def load_plugin_manifest_file(
    path: Path, *, mactrl_version: str | None = None, core_version: str | None = None, materialize: bool = False,
) -> dict[str, Any]:
    """Load and validate a schema_version=1 or 2 plugin manifest from a YAML or JSON file."""
    resolved = path.expanduser()
    if resolved.suffix.lower() not in (".json", ".yaml", ".yml"):
        raise ValueError(f"Unsupported plugin manifest format {resolved.suffix!r}; expected .yaml, .yml, or .json.")
    return _validate_manifest_dict(
        _decode_structured_file(resolved, materialize=materialize),
        label=str(resolved), mactrl_version=mactrl_version, core_version=core_version,
    )


_T = TypeVar("_T")


def _apply_plugin_vars(spec: _T, *, variables: Mapping[str, str], extra_env: Mapping[str, str] = ()) -> _T:  # type: ignore[assignment]
    assert isinstance(spec, _ExecutableSpec)
    updates: dict[str, Any] = {"argv": spec.argv, "when_installed": spec.when_installed}
    if isinstance(spec, _EnvExecutableSpec):
        updates["env"] = {**spec.env, **dict(extra_env)}
    if isinstance(spec, ExternalPhaseSpec):
        updates.update(dry_run_args=spec.dry_run_args, json_args=spec.json_args)
    elif isinstance(spec, ExternalCommandSpec):
        updates.update(completion_argv=spec.completion_argv, subcommand_completion_argv=spec.subcommand_completion_argv)
    return spec.model_copy(update=expand_templates(updates, variables, pattern=_PLACEHOLDER_RE))  # type: ignore[return-value]


def _parse_executable_entry(
    raw: Mapping[str, Any], cls: type[_ExecutableSpec], *, fields: Sequence[str], require_name: bool = False,
) -> Any | None:
    if not isinstance(raw, Mapping) or not raw.get("argv") or (require_name and not raw.get("name")):
        return None
    payload: dict[str, Any] = {"argv": list(raw["argv"]), **({"name": raw["name"]} if require_name else {})}
    if cls is ExternalPhaseSpec:
        kind = _KIND_ALIASES.get(str(raw.get("kind") or "step"), str(raw.get("kind") or "step"))
        payload.update(kind=kind if kind in _VALID_KINDS else "step", title=raw.get("title") or raw.get("description") or "")
    for key in fields:
        if raw.get(key) is not None:
            payload[key] = raw[key]
    return cls.model_validate(payload)


_PHASE_MANIFEST_FIELDS = ("when_installed", "after", "before", "dry_run_args", "json_args", "optional", "env", "timeout_s")
_CMD_MANIFEST_FIELDS = ("when_installed", "description", "completion_argv", "subcommand_completion_argv", "env")


def _merge_owned_section(
    entries: Iterable[tuple[str, str, _T]], *, kind_label: str, allow_equal_dedup: bool = True,
    overrides: Iterable[tuple[str, _T]] = (), override_owner: str = "external",
) -> tuple[dict[str, _T], dict[str, str]]:
    merged: dict[str, _T] = {}
    owners: dict[str, str] = {}
    for owner, key, value in entries:
        if key in merged:
            if not allow_equal_dedup or merged[key] != value:
                raise ValueError(f"Conflicting {kind_label} {key!r} declared by plugins {owners[key]!r} and {owner!r}.")
            continue
        merged[key], owners[key] = value, owner
    for key, value in overrides:
        merged[key], owners[key] = value, override_owner
    return merged, owners


def _rewrite_python_source(
    reqs: Sequence[str],
    *,
    python_source: str | dict[str, str] | None,
    candidate_names: Sequence[str],
) -> list[str]:
    if not python_source or not reqs:
        return list(reqs)
    if isinstance(python_source, dict):
        updated: list[str] = []
        for raw in reqs:
            cleaned = raw.strip()
            if not cleaned or cleaned.startswith("-"):
                updated.append(cleaned)
                continue
            req = Requirement(cleaned)
            canon = canonicalize_name(req.name)
            url = python_source.get(canon)
            if url is None:
                updated.append(cleaned)
            else:
                marker_str = str(req.marker) if req.marker is not None else None
                updated.append(_format_requirement(canon, set(req.extras), SpecifierSet(), url, marker_str))
        return updated

    # String python_source: rewrite the matching distribution (or the first requirement, which is the plugin itself).
    wanted = {canonicalize_name(n) for n in candidate_names if n}
    parsed: list[tuple[str, Requirement | None]] = []
    match_idx: int | None = None
    first_req_idx: int | None = None
    for idx, raw in enumerate(reqs):
        cleaned = raw.strip()
        if not cleaned or cleaned.startswith("-"):
            parsed.append((cleaned, None))
            continue
        req = Requirement(cleaned)
        parsed.append((cleaned, req))
        if first_req_idx is None:
            first_req_idx = idx
        if match_idx is None and canonicalize_name(req.name) in wanted:
            match_idx = idx
    target_idx = match_idx if match_idx is not None else first_req_idx
    if target_idx is None:
        return list(reqs)
    out: list[str] = []
    for idx, (cleaned, req) in enumerate(parsed):
        if idx == target_idx and req is not None:
            canon = canonicalize_name(req.name)
            marker_str = str(req.marker) if req.marker is not None else None
            out.append(_format_requirement(canon, set(req.extras), SpecifierSet(), python_source, marker_str))
        else:
            out.append(cleaned)
    return out


def merge_plugin_requires(
    specs: Sequence[tuple[str, PluginRequiresSpec]],
) -> tuple[PluginRequiresSpec, dict[str, dict[str, tuple[str, ...]]]]:
    """Deduplicate multi-manager `PluginRequiresSpec` entries across active plugins with attribution."""
    taps: list[str] = []
    formulae: list[str] = []
    casks: list[str] = []
    trusted: list[str] = []
    restart_service: list[str] = []
    python_raw: list[str] = []
    overrides_raw: list[str] = []
    checks_raw: list[str] = []
    npm_items: list[str] = []
    cargo_items: list[str] = []
    sources: dict[str, dict[str, list[str]]] = {
        "brew/tap": {},
        "brew/formula": {},
        "brew/cask": {},
        "python": {},
        "npm": {},
        "cargo": {},
    }

    def _record(group: str, item: str, plugin_name: str, target: list[str]) -> None:
        if item not in sources[group]:
            sources[group][item] = [plugin_name]
            target.append(item)
        elif plugin_name not in sources[group][item]:
            sources[group][item].append(plugin_name)

    for plugin_name, req in specs:
        for tap in req.brew_taps:
            _record("brew/tap", normalize_brew_tap(tap), plugin_name, taps)
        for formula in req.brew_formulae:
            _record("brew/formula", normalize_brew_formula(formula), plugin_name, formulae)
        for cask in req.brew_casks:
            _record("brew/cask", normalize_brew_cask(cask), plugin_name, casks)
        for item in req.brew_trusted:
            norm = normalize_brew_cask(normalize_brew_formula(item))
            if norm not in trusted:
                trusted.append(norm)
        for formula in req.brew_restart_service:
            norm = normalize_brew_formula(formula)
            if norm not in restart_service:
                restart_service.append(norm)
        for line in req.python:
            python_raw.append(line)
            if not line.startswith("-"):
                canon = canonicalize_name(Requirement(line).name)
                sources["python"].setdefault(canon, [])
                if plugin_name not in sources["python"][canon]:
                    sources["python"][canon].append(plugin_name)
        overrides_raw.extend(req.python_overrides)
        checks_raw.extend(req.python_checks)
        for pkg in req.npm:
            _record("npm", pkg, plugin_name, npm_items)
        for crate in req.cargo:
            _record("cargo", crate, plugin_name, cargo_items)

    merged_requires = PluginRequiresSpec(
        brew_taps=taps,
        brew_formulae=formulae,
        brew_casks=casks,
        brew_trusted=trusted,
        brew_restart_service=restart_service,
        python=merge_python_requirements((), python_raw),
        python_overrides=merge_python_overrides((), overrides_raw),
        python_checks=merge_python_checks((), checks_raw),
        npm=npm_items,
        cargo=cargo_items,
    )
    frozen_sources = {
        group: {item: tuple(owners) for item, owners in items.items()}
        for group, items in sources.items()
        if items
    }
    return merged_requires, frozen_sources


def _parse_github_source_parts(source: str) -> tuple[str, str, str, str | None]:
    match = _GITHUB_SOURCE_RE.fullmatch(source.strip())
    if match is None:
        raise ValueError(f"Invalid github: plugin source {source!r}.")
    owner, repo, ref, subdir = match.groups()
    return owner, repo, ref or "main", subdir


def plugin_cache_root(profile: Any) -> Path:
    """Cache directory for remote plugin checkouts (`<cache_dir>/plugins`)."""
    raw_cache = getattr(profile, "cache_dir", "") or ""
    return core_cache_dir(explicit=raw_cache or None) / "plugins"


def _github_checkout_dir(cache_root: Path, owner: str, repo: str) -> Path:
    return cache_root / f"{owner}__{repo}"


def _derive_fallback_plugin_name(spec: PluginLoadSpec) -> str:
    if spec.name:
        return spec.name
    if spec.source:
        if spec.source.startswith("path:"):
            candidate = Path(spec.source[5:].strip()).expanduser().name
            if candidate and _NAME_RE.fullmatch(candidate):
                return candidate
        elif spec.source.startswith("github:"):
            _, repo, _, subdir = _parse_github_source_parts(spec.source)
            if subdir:
                tail = Path(subdir).name
                if tail and _NAME_RE.fullmatch(tail):
                    return tail
            if _NAME_RE.fullmatch(repo):
                return repo
        elif spec.source.startswith("pypi:"):
            req = Requirement(spec.source[5:].strip())
            return canonicalize_name(req.name)
    if spec.manifest:
        path = Path(spec.manifest).expanduser()
        candidate = path.parent.name if path.name in ("mactrl-plugin.yaml", "mactrl-plugin.yml", "mactrl-plugin.json") else path.stem
        if candidate and _NAME_RE.fullmatch(candidate):
            return candidate
    raise ValueError("Cannot derive plugin name; set `name:` explicitly.")


def _find_monorepo_root(plugin_dir: Path) -> Path | None:
    """Locate the enclosing monorepo root containing ``packages/core/pyproject.toml``, if any."""
    resolved = plugin_dir.resolve()
    for candidate in (resolved, *resolved.parents[:5]):
        if (candidate / "packages" / "core" / "pyproject.toml").is_file():
            try:
                resolved.relative_to(candidate / "packages")
            except ValueError:
                continue
            return candidate
    return None


def _read_pyproject(pkg_dir: Path, *, materialize: bool = False) -> dict[str, Any] | None:
    pyproject = pkg_dir / "pyproject.toml"
    if not pyproject.is_file():
        return None
    try:
        data = _decode_structured_file(pyproject, materialize=materialize)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _monorepo_package_index(repo_root: Path) -> dict[str, Path]:
    """Map canonical distribution names in ``<repo_root>/packages/**`` to their package directories."""
    packages_root = repo_root / "packages"
    if not packages_root.is_dir():
        return {}
    index: dict[str, Path] = {}
    for child in sorted(packages_root.iterdir()):
        if not child.is_dir():
            continue
        sub_dirs = [child] if (child / "pyproject.toml").is_file() else []
        if child.name == "integrations":
            sub_dirs.extend(
                nested for nested in sorted(child.iterdir())
                if nested.is_dir() and (nested / "pyproject.toml").is_file()
            )
        for pkg_dir in sub_dirs:
            meta = _read_pyproject(pkg_dir)
            proj_name = str((meta.get("project") or {}).get("name") or "").strip() if meta else ""
            if proj_name:
                index[canonicalize_name(proj_name)] = pkg_dir.resolve()
    return index


def _resolve_monorepo_transitive_python_reqs(
    plugin_dir: Path,
    direct_reqs: Sequence[str],
    *,
    repo_root: Path,
    repo_index: Mapping[str, Path] | None = None,
) -> list[str]:
    """Auto-wire transitive internal monorepo Python dependencies as ``<dist> @ file://...`` (P-04, P-05)."""
    pkg_index = repo_index if repo_index is not None else _monorepo_package_index(repo_root)
    if not pkg_index:
        return list(direct_reqs)

    extras_by_dist: dict[str, set[str]] = {}
    queue: list[str] = []
    seen: set[str] = set()

    def _enqueue(dist_canon: str, extras: Sequence[str] = ()) -> None:
        if dist_canon not in pkg_index:
            return
        bucket = extras_by_dist.setdefault(dist_canon, set())
        prev_size = len(bucket)
        bucket.update(extras)
        if dist_canon not in seen or len(bucket) > prev_size:
            seen.add(dist_canon)
            queue.append(dist_canon)

    plugin_meta = _read_pyproject(plugin_dir)
    if plugin_meta:
        root_name = str((plugin_meta.get("project") or {}).get("name") or "").strip()
        if root_name:
            _enqueue(canonicalize_name(root_name))

    for raw in direct_reqs:
        cleaned = _strip_req_comment(raw)
        if not cleaned or cleaned.startswith("-"):
            continue
        try:
            req = Requirement(cleaned)
        except InvalidRequirement:
            continue
        canon = canonicalize_name(req.name)
        if canon in pkg_index:
            _enqueue(canon, sorted(req.extras))

    while queue:
        dist_canon = queue.pop(0)
        pkg_dir = pkg_index[dist_canon]
        meta = _read_pyproject(pkg_dir)
        if not meta:
            continue
        project = meta.get("project") or {}
        dep_lines: list[str] = list(project.get("dependencies") or ())
        opt_deps = project.get("optional-dependencies") or {}
        for extra_name in sorted(extras_by_dist.get(dist_canon, ())):
            dep_lines.extend(opt_deps.get(extra_name) or ())
        for dep_raw in dep_lines:
            try:
                dep_req = Requirement(str(dep_raw))
            except InvalidRequirement:
                continue
            dep_canon = canonicalize_name(dep_req.name)
            if dep_canon in pkg_index:
                _enqueue(dep_canon, sorted(dep_req.extras))

    if not extras_by_dist:
        return list(direct_reqs)

    internal_file_reqs = [
        _format_requirement(dist_canon, extras_by_dist[dist_canon], SpecifierSet(), f"file://{pkg_index[dist_canon]}", None)
        for dist_canon in sorted(extras_by_dist)
    ]
    # Replace any existing non-file or matching internal requirement entries while preserving order & extras.
    filtered_direct: list[str] = []
    for raw in direct_reqs:
        cleaned = _strip_req_comment(raw)
        if not cleaned or cleaned.startswith("-"):
            filtered_direct.append(raw)
            continue
        try:
            req = Requirement(cleaned)
        except InvalidRequirement:
            filtered_direct.append(raw)
            continue
        canon = canonicalize_name(req.name)
        if canon in extras_by_dist:
            # Drop the bare/unrewritten internal requirement so the file:// requirement merges cleanly.
            continue
        filtered_direct.append(raw)
    return merge_python_requirements(internal_file_reqs, filtered_direct)


def _expand_var_map(manifest_vars: Mapping[str, Any] | None, profile_vars: Mapping[str, str]) -> dict[str, str]:
    merged: dict[str, str] = {}
    if isinstance(manifest_vars, Mapping):
        for key, val in manifest_vars.items():
            if val is not None:
                merged[str(key)] = str(val)
    for key, val in profile_vars.items():
        merged[str(key)] = str(val)
    # Expose both `{key}` (v1 compatibility) and `{vars.key}` (v2 canonical).
    expanded: dict[str, str] = {}
    for key, val in merged.items():
        expanded[key] = val
        expanded[f"vars.{key}"] = val
    return expanded


def _service_from_manifest_entry(
    raw: Mapping[str, Any],
    *,
    owner: str,
    default_module: str | None,
    variables: Mapping[str, str],
) -> PluginServiceSpec | None:
    if not isinstance(raw, Mapping) or not raw.get("label") or not raw.get("program_arguments"):
        return None
    payload = dict(raw)
    anchored = bool(payload.pop("anchored", False))
    service_module = payload.pop("module", None)
    raw_require_paths = payload.pop("require_paths", None)
    payload.pop("service_suffix", None)
    effective_module = str(service_module).strip() if isinstance(service_module, str) and service_module.strip() else default_module

    require_paths = [
        item.strip() for item in (raw_require_paths if isinstance(raw_require_paths, list) else ())
        if isinstance(item, str) and item.strip()
    ]
    spec = ServiceSpec.model_validate(expand_templates(payload, variables, pattern=_PLACEHOLDER_RE))
    return PluginServiceSpec(
        spec=spec,
        owner=owner,
        module=effective_module,
        anchored=anchored,
        require_paths=tuple(expand_templates(require_paths, variables, pattern=_PLACEHOLDER_RE)),
    )


def _parse_uninstall_entries(raw_uninstall: Any, *, variables: Mapping[str, str]) -> tuple[tuple[str, ...], ...]:
    if not isinstance(raw_uninstall, list):
        return ()
    steps: list[tuple[str, ...]] = []
    for item in raw_uninstall:
        argv = item.get("argv") if isinstance(item, Mapping) else item
        if isinstance(argv, list):
            steps.append(tuple(_validate_argv(expand_templates(list(map(str, argv)), variables, pattern=_PLACEHOLDER_RE))))
    return tuple(steps)


def _source_roots(profile_dir: Path | None, cache_root: Path | None, source_dir: Path | None,
                  enabled_modules: set[str] | None = None) -> SourceRoots:
    return SourceRoots(
        profile_dir=profile_dir if profile_dir is not None else Path.cwd(),
        cache_dir=cache_root.parent if cache_root is not None else core_cache_dir(),
        source_dir=source_dir,
        enabled_modules=frozenset(enabled_modules) if enabled_modules is not None else None,
    )


def _load_one_plugin(
    spec: PluginLoadSpec, *, enabled_modules: set[str], profile_dir: Path | None,
    cache_root: Path | None = None, source_dir: Path | None = None,
    mactrl_version: str | None = None, core_version: str | None = None,
    repo_indices: dict[Path, dict[str, Path]] | None = None,
) -> LoadedPlugin:
    active = spec.enabled and (spec.module is None or spec.module in enabled_modules)
    source_label = spec.source or (spec.name or "inline")
    if not active:
        plugin_name = _derive_fallback_plugin_name(spec)
        if spec.manifest is not None and source_label == "inline":
            source_label = str(Path(spec.manifest).expanduser())
        return LoadedPlugin(name=plugin_name, slug=plugin_name, active=False, status="inactive", source=source_label, module=spec.module)

    manifest_data: dict[str, Any] = {}
    plugin_dir: str | None = None
    plugin_cache_checkout: str | None = None
    effective_python_source: str | dict[str, str] | None = spec.python_source
    status: PluginStatus = "active"
    extra_python_reqs: list[str] = []
    manifest_errors: list[Exception] = []

    def _abi_loader(path: Path) -> dict[str, Any]:
        try:
            return load_plugin_manifest_file(path, mactrl_version=mactrl_version, core_version=core_version)
        except (OSError, ValueError) as exc:
            manifest_errors.append(exc)
            raise

    decl = {"name": spec.name, "source": spec.source, "manifest": spec.manifest, "enabled": spec.enabled, "module": spec.module}
    obs = observe_plugin_source(decl, _source_roots(profile_dir, cache_root, source_dir, enabled_modules),
                                purpose="load", manifest_loader=_abi_loader)
    if obs.status == "invalid":
        if manifest_errors:
            raise manifest_errors[-1]
        if spec.source is not None and spec.source.startswith("path:"):
            target_dir = Path(spec.source[5:].strip()).expanduser()
            target_dir = (profile_dir / target_dir).resolve() if (not target_dir.is_absolute() and profile_dir is not None) else target_dir.resolve()
            raise FileNotFoundError(f"Plugin path has neither mactrl-plugin.yaml nor pyproject.toml: {target_dir}")
        if spec.manifest is not None:
            mpath = Path(spec.manifest).expanduser()
            raise FileNotFoundError(f"Plugin manifest not found: {(profile_dir / mpath).resolve() if (not mpath.is_absolute() and profile_dir is not None) else mpath}")
        raise ValueError(f"Invalid plugin source declaration: {source_label}")

    if obs.status == "ready":
        manifest_data = dict(obs.manifest or {})
        plugin_dir = str(obs.plugin_dir) if obs.plugin_dir is not None else None
        plugin_cache_checkout = str(obs.checkout) if obs.checkout is not None else None
        if spec.manifest is not None and obs.manifest_path is not None:
            source_label = str(obs.manifest_path)
        elif spec.source is None and spec.manifest is None and obs.plugin_dir is not None and source_dir is not None:
            try:
                source_label = f"monorepo:{obs.plugin_dir.relative_to(source_dir.resolve()).as_posix()}"
            except ValueError:
                pass
        if spec.source is not None and spec.source.startswith("pypi:"):
            extra_python_reqs.append(spec.source[5:].strip())
        elif spec.manifest is None and obs.plugin_dir is not None:
            if obs.manifest_path is None and not spec.requires.python:
                extra_python_reqs.append(f"{obs.name} @ file://{obs.plugin_dir}")
            effective_python_source = effective_python_source or f"file://{obs.plugin_dir}"
    elif obs.status == "uncached" and spec.source is not None:
        status = "uncached"
        if spec.source.startswith("github:") and obs.uri:
            if not spec.requires.python:
                extra_python_reqs.append(f"{spec.name or obs.name} @ {obs.uri}")
            effective_python_source = effective_python_source or obs.uri
        elif spec.source.startswith("pypi:"):
            extra_python_reqs.append(spec.source[5:].strip())

    plugin_name = spec.name or str(manifest_data.get("name") or "") or _derive_fallback_plugin_name(spec)
    _validate_identifier(plugin_name, "Plugin name")
    manifest_req = PluginRequiresSpec.model_validate(manifest_data.get("requires") or {})
    inline_extra_req = PluginRequiresSpec(python=extra_python_reqs) if extra_python_reqs else PluginRequiresSpec()
    combined_req, _ = merge_plugin_requires([(plugin_name, manifest_req), (plugin_name, inline_extra_req), (plugin_name, spec.requires)])
    if effective_python_source is not None and combined_req.python:
        candidates = [str(manifest_data.get(k) or "") for k in ("distribution", "name", "package")] + [plugin_name]
        combined_req = combined_req.model_copy(update={
            "python": _rewrite_python_source(combined_req.python, python_source=effective_python_source, candidate_names=candidates)
        })
    if plugin_dir is not None and (mono_root := _find_monorepo_root(Path(plugin_dir))) is not None:
        cached_index = repo_indices.setdefault(mono_root, _monorepo_package_index(mono_root)) if repo_indices is not None else None
        combined_req = combined_req.model_copy(update={
            "python": _resolve_monorepo_transitive_python_reqs(Path(plugin_dir), combined_req.python, repo_root=mono_root, repo_index=cached_index)
        })

    effective_vars = _expand_var_map(manifest_data.get("vars"), spec.vars)
    executable_sections = {}
    for section, model, fields, inline, extra_env in (
        ("phases", ExternalPhaseSpec, _PHASE_MANIFEST_FIELDS, spec.phases, spec.env),
        ("commands", ExternalCommandSpec, _CMD_MANIFEST_FIELDS, spec.commands, spec.env),
        ("inventory", ExternalInventorySpec, ("when_installed",), spec.inventory, {}),
    ):
        raw = manifest_data.get(section) or ()
        keyed = isinstance(inline, Mapping)
        rows = (raw.items() if isinstance(raw, Mapping) else ()) if keyed else ((None, row) for row in raw)
        by_name = {}
        for key, row in rows:
            parsed = _parse_executable_entry(row, model, fields=fields, require_name=not keyed)
            if parsed is None:
                continue
            name = _validate_identifier(str(key), "Plugin command name") if keyed else parsed.name
            by_name[name] = _apply_plugin_vars(parsed, variables=effective_vars, extra_env=extra_env)
        for name, item in (inline.items() if keyed else ((item.name, item) for item in inline)):
            by_name[name] = _apply_plugin_vars(item, variables=effective_vars, extra_env=extra_env)
        executable_sections[section] = by_name
    services_out = tuple(
        parsed_svc for raw_svc in (manifest_data.get("services") or ())
        if (parsed_svc := _service_from_manifest_entry(raw_svc, owner=plugin_name, default_module=spec.module, variables=effective_vars)) is not None
    )
    raw_mcp = manifest_data.get("mcp_servers")
    mcp_out = {str(k): dict(v) for k, v in (raw_mcp.items() if isinstance(raw_mcp, Mapping) else ()) if isinstance(v, Mapping)}
    raw_fragment = manifest_data.get("claude_settings_fragment") or manifest_data.get("claude_fragment")
    return LoadedPlugin(
        name=plugin_name, slug=_derive_fallback_plugin_name(spec), active=active, status=status, source=source_label,
        module=spec.module, plugin_dir=plugin_dir, cache_dir=plugin_cache_checkout, requires=combined_req,
        phases=tuple(executable_sections["phases"].values()), commands=executable_sections["commands"],
        inventory=tuple(executable_sections["inventory"].values()),
        services=services_out, mcp_servers=mcp_out,
        claude_settings_fragment=dict(raw_fragment) if isinstance(raw_fragment, Mapping) and raw_fragment else {},
        uninstall=_parse_uninstall_entries(manifest_data.get("uninstall"), variables=effective_vars),
        required_plugins=tuple(manifest_req.plugins),
        vars={k: v for k, v in effective_vars.items() if not k.startswith("vars.")},
    )


def resolve_profile_plugins(profile: Any, *, mactrl_version: str | None = None, core_version: str | None = None) -> ResolvedPlugins:
    """Resolve all `profile.plugins` (source/manifest/inline/monorepo) merged with direct `external_*` entries."""
    enabled_modules = set(getattr(profile, "enabled_modules", ()) or ())
    profile_str = _profile_path_str(profile)
    profile_dir = Path(profile_str).parent if profile_str else None
    cache_root, source_dir = plugin_cache_root(profile), resolve_source_dir(profile)
    loaded: list[LoadedPlugin] = []
    seen_plugin_names: set[str] = set()
    repo_indices: dict[Path, dict[str, Path]] = {}
    for spec in tuple(getattr(profile, "plugins", ()) or ()):
        plugin = _load_one_plugin(
            spec, enabled_modules=enabled_modules, profile_dir=profile_dir, cache_root=cache_root,
            source_dir=source_dir, mactrl_version=mactrl_version, core_version=core_version, repo_indices=repo_indices,
        )
        if plugin.name in seen_plugin_names:
            raise ValueError(f"Duplicate plugin name: {plugin.name!r}.")
        seen_plugin_names.add(plugin.name)
        loaded.append(plugin)

    active_plugins = [p for p in loaded if p.active]
    active_identities = {p.name for p in active_plugins} | {p.slug for p in active_plugins if p.slug}
    merged_requires, sources_by_item = merge_plugin_requires([(p.name, p.requires) for p in active_plugins])
    missing_plugin_deps = {
        p.name: missing for p in active_plugins
        if (missing := tuple(dep for dep in p.required_plugins if dep not in active_identities))
    }
    phase_map, phase_sources = _merge_owned_section(
        ((f"plugin:{p.name}", phase.name, phase) for p in active_plugins for phase in p.phases), kind_label="phase",
        overrides=((phase.name, phase) for phase in (getattr(profile, "external_phases", ()) or ())),
    )
    commands_out, _ = _merge_owned_section(
        ((p.name, k, v) for p in active_plugins for k, v in p.commands.items()), kind_label="command",
        overrides=(getattr(profile, "external_commands", {}) or {}).items(),
    )
    inv_map, _ = _merge_owned_section(
        ((p.name, inv.name, inv) for p in active_plugins for inv in p.inventory), kind_label="inventory provider",
        overrides=((inv.name, inv) for inv in (getattr(profile, "external_inventory", ()) or ())),
    )
    svc_map, _ = _merge_owned_section(
        ((p.name, svc.spec.label, svc) for p in active_plugins for svc in p.services),
        kind_label="service", allow_equal_dedup=False,
    )
    mcp_out, mcp_owners = _merge_owned_section(
        ((p.name, k, dict(v)) for p in active_plugins for k, v in p.mcp_servers.items()), kind_label="MCP server",
    )
    return ResolvedPlugins(
        plugins=tuple(loaded), requires=merged_requires, phases=tuple(phase_map.values()), commands=commands_out,
        inventory=tuple(inv_map.values()), services=tuple(svc_map.values()), mcp_servers=mcp_out, mcp_owners=mcp_owners,
        claude_settings_fragments={p.name: dict(p.claude_settings_fragment) for p in active_plugins if p.claude_settings_fragment},
        uninstall_by_plugin={p.name: p.uninstall for p in active_plugins if p.uninstall},
        missing_plugin_deps=missing_plugin_deps, phase_sources=phase_sources, sources_by_item=sources_by_item,
        plugin_dirs={p.name: p.plugin_dir for p in active_plugins if p.plugin_dir},
    )


def _ownership_ledger_path(profile: Any) -> Path | None:
    raw = getattr(profile, "state_dir", None)
    if not raw:
        return None
    return core_state_dir(explicit=str(raw)) / OWNERSHIP_FILE


def _ownership_store(state_dir: Path) -> ResourceStore:
    return ResourceStore(ResourceSpec(
        path=Path(state_dir).expanduser() / OWNERSHIP_FILE, codec="json", optional=True,
        default_factory=lambda: {"schema_version": 2, "plugins": {}}, file_mode=0o644,
    ))


def _normalize_ledger(data: Any) -> dict[str, Any]:
    return {"schema_version": 2, "plugins": dict(data["plugins"])} if (
        isinstance(data, Mapping) and isinstance(data.get("plugins"), Mapping)
    ) else {"schema_version": 2, "plugins": {}}


def load_ownership_ledger(state_dir: Path) -> dict[str, Any]:
    """Load `{state_dir}/ownership.json` mapping plugins to their owned services, MCP servers, cache dirs, and uninstall steps."""
    path = Path(state_dir).expanduser() / OWNERSHIP_FILE
    if not path.is_file():
        return {"schema_version": 2, "plugins": {}}
    try:
        return _normalize_ledger(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {"schema_version": 2, "plugins": {}}


def transition_ownership_ledger(
    state_dir: Path, event: Literal["record_active", "clear_manager", "cleanup_done"], *,
    resolved: ResolvedPlugins | None = None, manager: str | None = None,
    active_plugins: Iterable[str] | None = None, ledger_key: str | None = None,
) -> dict[str, Any]:
    """Apply one ownership state transition to `{state_dir}/ownership.json` with CAS retry."""
    store = _ownership_store(state_dir)
    updated: dict[str, Any] = {"schema_version": 2, "plugins": {}}
    for _ in range(4):
        try:
            rev = store.read()
            plugins_map, expected_rev = dict(_normalize_ledger(rev.value)["plugins"]), rev.rev
        except Exception:
            plugins_map, expected_rev = {}, None
        changed = False
        if event == "record_active":
            assert resolved is not None
            active_names: set[str] = set()
            for p in resolved.plugins:
                if not p.active:
                    continue
                active_names.add(p.name)
                plugins_map[p.name] = {
                    "slug": p.slug or p.name, "source": p.source, "services": sorted(s.spec.label for s in p.services),
                    "mcp_servers": sorted(p.mcp_servers), "npm": list(p.requires.npm), "python": list(p.requires.python),
                    "uninstall": [list(s) for s in p.uninstall], "cache_dir": p.cache_dir,
                    "claude_settings_owner": str(p.claude_settings_fragment.get("owner") or "") or None,
                }
            for key in list(plugins_map):
                if key in active_names:
                    continue
                entry = plugins_map[key]
                if not isinstance(entry, Mapping):
                    del plugins_map[key]
                elif entry.get("npm") or entry.get("python"):
                    plugins_map[key] = {**dict(entry), "pending_prune": True}
                elif entry.get("pending_prune") or (not entry.get("uninstall") and not entry.get("cache_dir")):
                    del plugins_map[key]
            changed = True
        elif event == "clear_manager":
            assert manager is not None
            active_set = set(active_plugins) if active_plugins is not None else None
            for key in list(plugins_map):
                entry = plugins_map[key]
                if (active_set is not None and key in active_set) or not isinstance(entry, Mapping):
                    continue
                if active_set is None and not entry.get("pending_prune"):
                    continue
                upd = dict(entry)
                if upd.get(manager):
                    upd[manager] = []
                    changed = True
                has_pkg = bool(upd.get("npm") or upd.get("python"))
                has_cleanup = bool(not upd.get("pending_prune") and (upd.get("uninstall") or upd.get("cache_dir")))
                if not has_pkg and not has_cleanup:
                    del plugins_map[key]
                    changed = True
                elif changed:
                    if has_pkg and not upd.get("pending_prune"):
                        upd["pending_prune"] = True
                    plugins_map[key] = upd
        elif event == "cleanup_done" and ledger_key is not None and ledger_key in plugins_map:
            entry = plugins_map[ledger_key]
            rem_npm = list(entry.get("npm") or ()) if isinstance(entry, Mapping) else []
            rem_py = list(entry.get("python") or ()) if isinstance(entry, Mapping) else []
            if rem_npm or rem_py:
                plugins_map[ledger_key] = {
                    "slug": str(entry.get("slug") or ledger_key) if isinstance(entry, Mapping) else ledger_key,
                    "npm": rem_npm, "python": rem_py, "pending_prune": True,
                }
            else:
                del plugins_map[ledger_key]
            changed = True
        updated = {"schema_version": 2, "plugins": plugins_map}
        if not changed:
            return updated
        try:
            store.save(updated, expected_rev=expected_rev)
            return updated
        except CasConflictError:
            continue
    return updated


def record_plugin_ownership(profile: Any, resolved: ResolvedPlugins) -> dict[str, Any]:
    """Record active plugin ownership into `{state_dir}/ownership.json` (services, MCP, npm, uninstall, cache dirs)."""
    ledger_path = _ownership_ledger_path(profile)
    return {"schema_version": 2, "plugins": {}} if ledger_path is None else transition_ownership_ledger(
        ledger_path.parent, "record_active", resolved=resolved
    )


def clear_pending_pruned_ownership(state_dir: Path, manager: str, *, active_plugins: Iterable[str] | None = None) -> None:
    """Clear `manager` ('npm' or 'python') from inactive/removed plugin entries after sync has pruned them."""
    transition_ownership_ledger(state_dir, "clear_manager", manager=manager, active_plugins=active_plugins)


def run_plugin_uninstall(
    profile: Any,
    plugin_name: str,
    *,
    dry_run: bool = False,
    runner: Runner | None = None,
    prune_cache: bool = True,
) -> dict[str, Any]:
    """Run a disabled/removed plugin's declared `uninstall` steps and prune unshared cache checkouts (D-19)."""
    resolved = resolve_profile_plugins(profile)
    state_raw = getattr(profile, "state_dir", None)
    state_root = core_state_dir(explicit=str(state_raw)) if state_raw else None
    ledger = load_ownership_ledger(state_root) if state_root is not None else {"schema_version": 2, "plugins": {}}
    plugins_map = dict(ledger.get("plugins") or {})

    target_plugin = next(
        (p for p in resolved.plugins if p.name == plugin_name or p.slug == plugin_name),
        None,
    )
    ledger_key = plugin_name
    if ledger_key not in plugins_map:
        for key, entry in plugins_map.items():
            if isinstance(entry, Mapping) and entry.get("slug") == plugin_name:
                ledger_key = key
                break
    ledger_entry = plugins_map.get(ledger_key) if isinstance(plugins_map.get(ledger_key), Mapping) else None

    raw_steps: list[list[str]] = []
    if target_plugin is not None and target_plugin.uninstall:
        raw_steps = [list(step) for step in target_plugin.uninstall]
    elif ledger_entry and isinstance(ledger_entry.get("uninstall"), list):
        raw_steps = [list(step) for step in ledger_entry["uninstall"] if isinstance(step, list) and step]

    actions: list[str] = []
    warnings: list[str] = []
    errors: list[str] = []
    run = system_runner if runner is None else runner
    plugin_dirs = resolved.plugin_dirs
    extra_vars = {f"plugin_dir:{pname}": pdir for pname, pdir in plugin_dirs.items()}

    for raw_argv in raw_steps:
        argv = expand_argv(raw_argv, profile, extra_vars=extra_vars)
        if not is_binary_installed(argv[0]):
            warnings.append(f"uninstall step skipped ({argv[0]} is not installed)")
            continue
        exec_argv = [*argv, "--dry-run"] if (dry_run and "--dry-run" not in argv) else list(argv)
        actions.append(" ".join(exec_argv))
        if dry_run:
            continue
        env = expand_env({}, profile, extra_vars=extra_vars, plugin_dirs=plugin_dirs)
        try:
            proc = run(exec_argv, env=env, capture=True, timeout=300.0)
        except OSError as exc:
            errors.append(f"{argv[0]}: {exc}")
            continue
        if not succeeded(proc):
            errors.append(f"{' '.join(argv)}: {describe_failure(proc)}")

    pruned_cache_dirs: list[str] = []
    if prune_cache:
        candidate_cache: str | None = None
        if target_plugin is not None and target_plugin.cache_dir:
            candidate_cache = target_plugin.cache_dir
        elif ledger_entry and ledger_entry.get("cache_dir"):
            candidate_cache = str(ledger_entry["cache_dir"])
        if candidate_cache:
            # Never remove a shared monorepo checkout while other active plugins still use it.
            still_shared = any(
                p.active
                and p.name != (target_plugin.name if target_plugin else ledger_key)
                and p.cache_dir == candidate_cache
                for p in resolved.plugins
            )
            cache_path = Path(candidate_cache)
            if not still_shared and cache_path.is_dir():
                pruned_cache_dirs.append(str(cache_path))
                actions.append(f"prune plugin cache {cache_path}")
                if not dry_run:
                    shutil.rmtree(cache_path, ignore_errors=True)

    if not dry_run and not errors and state_root is not None and ledger_key in plugins_map:
        transition_ownership_ledger(state_root, "cleanup_done", ledger_key=ledger_key)

    return {
        "plugin": target_plugin.name if target_plugin is not None else ledger_key,
        "dry_run": dry_run,
        "ok": not errors,
        "actions": actions,
        "warnings": warnings,
        "errors": errors,
        "pruned_cache_dirs": pruned_cache_dirs,
    }


_FETCHED_REF_FILE = "mactrl-fetched-ref"
_PLUGIN_STAGING_PREFIX = ".staging-"
_PLUGIN_STAGING_MAX_AGE_S = 60 * 60


def _checkout_ref_marker(checkout: Path) -> Path:
    return checkout / ".git" / _FETCHED_REF_FILE


def _write_checkout_ref(checkout: Path, ref: str) -> None:
    git_dir = checkout / ".git"
    if git_dir.is_dir():
        _checkout_ref_marker(checkout).write_text(f"{ref.strip()}\n", encoding="utf-8")


def _checkout_has_payload(checkout: Path) -> bool:
    return (
        (checkout / "mactrl-plugin.yaml").is_file()
        or (checkout / "pyproject.toml").is_file()
        or (checkout / "packages" / "core" / "pyproject.toml").is_file()
    )


def _checkout_matches_ref(checkout: Path, ref: str, *, runner: Runner) -> bool:
    """Return True when `checkout` is a usable cached git checkout at `ref`."""
    if not (checkout / ".git").exists() or not _checkout_has_payload(checkout):
        return False
    marker = _checkout_ref_marker(checkout)
    if marker.is_file():
        try:
            return marker.read_text(encoding="utf-8").strip() == ref
        except OSError:
            return False
    # Pre-existing checkout without marker: verify via local git metadata (no network).
    head_proc = runner(["git", "-C", str(checkout), "rev-parse", "--verify", "-q", "HEAD^{commit}"], capture=True, timeout=15)
    if not succeeded(head_proc):
        return False
    head_sha = head_proc.stdout.decode("utf-8", errors="replace").strip()
    if not head_sha:
        return False
    if head_sha == ref or (len(ref) >= 7 and head_sha.startswith(ref)):
        return True
    branch_proc = runner(["git", "-C", str(checkout), "symbolic-ref", "--short", "-q", "HEAD"], capture=True, timeout=15)
    if succeeded(branch_proc) and branch_proc.stdout.decode("utf-8", errors="replace").strip() == ref:
        return True
    for candidate in (f"refs/remotes/origin/{ref}^{{commit}}", f"refs/tags/{ref}^{{commit}}", f"{ref}^{{commit}}"):
        ref_proc = runner(["git", "-C", str(checkout), "rev-parse", "--verify", "-q", candidate], capture=True, timeout=15)
        if succeeded(ref_proc) and ref_proc.stdout.decode("utf-8", errors="replace").strip() == head_sha:
            return True
    return False


def _clone_plugin_atomically(
    checkout: Path,
    *,
    url: str,
    ref: str,
    cache_root: Path,
    runner: Runner,
) -> str | None:
    """Clone `url` at `ref` into a staging directory and atomically rename to `checkout` on success.

    Returns an error string on failure (leaving no partial `<owner>__<repo>/.git` behind), or None on success.
    """
    staging_parent = Path(tempfile.mkdtemp(prefix=f"{_PLUGIN_STAGING_PREFIX}{checkout.name}-", dir=cache_root))
    staging_repo = staging_parent / "repo"
    try:
        cloned = runner(
            ["git", "clone", "--depth", "1", "--branch", ref, url, str(staging_repo)],
            capture=True,
            timeout=300,
        )
        if not succeeded(cloned):
            # Fallback for raw commit SHAs where `--branch <sha>` is rejected by git clone.
            shutil.rmtree(staging_repo, ignore_errors=True)
            cloned = runner(["git", "clone", "--depth", "1", url, str(staging_repo)], capture=True, timeout=300)
            if not succeeded(cloned):
                return describe_failure(cloned)
            fetched = runner(["git", "-C", str(staging_repo), "fetch", "--depth", "1", "origin", ref], capture=True, timeout=300)
            if not succeeded(fetched):
                return describe_failure(fetched)
            checked = runner(["git", "-C", str(staging_repo), "checkout", "--force", "FETCH_HEAD"], capture=True, timeout=120)
            if not succeeded(checked):
                return describe_failure(checked)
        if not staging_repo.exists():
            return f"git clone did not populate {staging_repo}"
        _write_checkout_ref(staging_repo, ref)
        if checkout.exists() and not (checkout / ".git").exists():
            shutil.rmtree(checkout, ignore_errors=True)
        os.replace(staging_repo, checkout)
        return None
    finally:
        shutil.rmtree(staging_parent, ignore_errors=True)


@dataclass(frozen=True)
class CheckoutTarget:
    """Declarative Git checkout target reconciled by ``converge_git_checkouts``."""

    name: str
    url: str
    dest: Path
    ref: str | None = None
    label: str = ""
    atomic_clone: bool = False
    allow_stale_offline: bool = False


@dataclass(frozen=True)
class CheckoutOutcome:
    """Summary of one ``converge_git_checkouts`` pass."""

    actions: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    failures: tuple[str, ...] = ()
    stale_offline: tuple[str, ...] = ()
    updated_any: bool = False


def converge_git_checkouts(
    targets: Sequence[CheckoutTarget], *, root: Path, dry_run: bool, runner: Runner,
    prune_candidates: Sequence[tuple[Path, str]] = (),
) -> CheckoutOutcome:
    """Converge declared Git checkouts (pinned ref or tracking branch) and optional stale directory prunes."""
    actions, warnings, failures, stale_offline, updated_any = [], [], [], [], False
    for path, action_msg in prune_candidates:
        actions.append(action_msg)
        if not dry_run:
            path.unlink(missing_ok=True) if path.is_symlink() else shutil.rmtree(path, ignore_errors=True)
            updated_any = True
    if not dry_run and targets:
        root.mkdir(parents=True, exist_ok=True)
    for item in targets:
        checkout, label = item.dest, item.label or item.name
        is_present = (checkout / ".git").exists() if item.ref is not None else (not checkout.is_symlink() and checkout.is_dir())
        action_text = (f"update {label} in {checkout}" if item.ref is not None else f"update {item.name}") if is_present else (
            f"clone {label} into {checkout}" if item.ref is not None else f"clone {label}"
        )
        if dry_run:
            actions.append(action_text)
            continue
        if is_present:
            if item.ref is not None:
                fetched = runner(["git", "-C", str(checkout), "fetch", "--depth", "1", "origin", item.ref], capture=True, timeout=300)
                if not succeeded(fetched):
                    if item.allow_stale_offline and _checkout_matches_ref(checkout, item.ref, runner=runner):
                        stale_offline.append(item.name)
                        warnings.append(f"{item.name}: stale/offline — using cached checkout at {item.ref} ({describe_failure(fetched)})")
                        actions.append(f"kept stale/offline cache for {label} in {checkout}")
                    else:
                        failures.append(f"{item.name}: {describe_failure(fetched)}")
                    continue
                checked = runner(["git", "-C", str(checkout), "checkout", "--force", "FETCH_HEAD"], capture=True, timeout=120)
                if not succeeded(checked):
                    failures.append(f"{item.name}: {describe_failure(checked)}")
                    continue
                _write_checkout_ref(checkout, item.ref)
            else:
                pulled = runner(["git", "-C", str(checkout), "pull", "--quiet"], capture=True, timeout=300)
                if not succeeded(pulled):
                    failures.append(f"{item.name}: {describe_failure(pulled)}")
                    continue
        elif item.atomic_clone and item.ref is not None:
            if (err := _clone_plugin_atomically(checkout, url=item.url, ref=item.ref, cache_root=root, runner=runner)) is not None:
                failures.append(f"{item.name}: {err}")
                continue
        else:
            cloned = runner(["git", "clone", "--depth", "1", item.url, str(checkout), "--quiet"], capture=True, timeout=300)
            if not succeeded(cloned):
                failures.append(f"{item.name}: {describe_failure(cloned)}")
                continue
        actions.append(action_text)
        updated_any = True
    return CheckoutOutcome(tuple(actions), tuple(warnings), tuple(failures), tuple(stale_offline), updated_any)


def _prune_plugin_staging(entries: Iterable[Path], *, dry_run: bool) -> tuple[list[str], list[str]]:
    """Report or remove old staging entries; mutating callers hold the plugins cache lock."""
    cutoff = time.time() - _PLUGIN_STAGING_MAX_AGE_S
    actions: list[str] = []
    warnings: list[str] = []
    for entry in entries:
        if not entry.name.startswith(_PLUGIN_STAGING_PREFIX):
            continue
        try:
            if entry.lstat().st_mtime >= cutoff:
                continue
            if dry_run:
                actions.append(f"prune stale plugin staging {entry}")
            elif remove_path_safe(entry):
                actions.append(f"pruned stale plugin staging {entry}")
        except FileNotFoundError:
            continue  # An unlocked dry run can race with checkout publication.
        except OSError as exc:
            warnings.append(f"could not prune stale plugin staging {entry}: {exc}")
    return actions, warnings


def run_fetch_plugins_phase(
    profile: Any, *, dry_run: bool, runner: Runner | None = None, only: Sequence[str] = (),
) -> PhaseResult:
    """Update cached `github:` plugins and sweep stale clone staging before brew/python sync."""
    enabled_modules = set(getattr(profile, "enabled_modules", ()) or ())
    cache_root, run, only_set = plugin_cache_root(profile), (system_runner if runner is None else runner), set(only)
    active_checkout_names: set[str] = set()
    targets: list[CheckoutTarget] = []
    seen_repos: set[tuple[str, str, str]] = set()
    for spec in tuple(getattr(profile, "plugins", ()) or ()):
        if not (spec.enabled and (spec.module is None or spec.module in enabled_modules)) or not spec.source or not spec.source.startswith("github:"):
            continue
        owner, repo, ref, subdir = _parse_github_source_parts(spec.source)
        active_checkout_names.add(f"{owner}__{repo}")
        name = spec.name or (Path(subdir).name if subdir else repo)
        if (only_set and name not in only_set and repo not in only_set) or (owner, repo, ref) in seen_repos:
            continue
        seen_repos.add((owner, repo, ref))
        display = repo if subdir else name
        targets.append(CheckoutTarget(
            display, f"https://github.com/{owner}/{repo}.git", _github_checkout_dir(cache_root, owner, repo),
            ref=ref, label=f"{display} ({owner}/{repo}@{ref})", atomic_clone=True, allow_stale_offline=True,
        ))
    if cache_root.is_symlink():
        return PhaseResult(name="plugins-fetch", status="failed", exit_code=1,
                           message=f"Refusing symlinked plugins cache: {cache_root}")
    if not targets and not cache_root.is_dir():
        return PhaseResult(name="plugins-fetch", status="ok", message="No remote GitHub plugins to fetch.")
    # Share the lock across `sync` and standalone `plugin update` without creating it in dry runs.
    staging_actions: list[str] = []
    staging_warnings: list[str] = []
    try:
        with nullcontext() if dry_run else file_lock(cache_root.with_name(".plugins.lock")):
            if cache_root.is_symlink():
                raise OSError(f"Refusing symlinked plugins cache: {cache_root}")
            entries = sorted(cache_root.iterdir()) if cache_root.is_dir() else []
            staging_actions, staging_warnings = _prune_plugin_staging(entries, dry_run=dry_run)
            prunes = [
                (entry, f"prune unreferenced plugin cache {entry}")
                for entry in entries if not only_set
                if not entry.name.startswith(".") and "__" in entry.name
                and entry.name not in active_checkout_names and entry.is_dir()
            ]
            outcome = converge_git_checkouts(targets, root=cache_root, dry_run=dry_run, runner=run, prune_candidates=prunes)
    except (OSError, ValueError) as exc:
        return PhaseResult(name="plugins-fetch", status="failed", message=str(exc), exit_code=1,
                           actions=tuple(staging_actions), warnings=tuple(staging_warnings))
    actions = (*staging_actions, *outcome.actions)
    warnings = (*staging_warnings, *outcome.warnings)
    details: dict[str, Any] = {"stale_offline": list(outcome.stale_offline)} if outcome.stale_offline else {}
    if outcome.failures:
        return PhaseResult(name="plugins-fetch", status="failed", message="; ".join(outcome.failures),
                           actions=actions, warnings=warnings, details=details, exit_code=1)
    changed = outcome.updated_any or bool(staging_actions) or (dry_run and bool(actions))
    message = ""
    if outcome.stale_offline:
        message = f"stale/offline: using cached checkout(s) for {', '.join(outcome.stale_offline)}"
    elif not targets and not actions:
        message = "No remote GitHub plugins to fetch."
    return PhaseResult(name="plugins-fetch", status="changed" if changed else "ok", message=message,
                       actions=actions, warnings=warnings, details=details)


def _profile_codec(path: Path) -> Literal["yaml", "json", "toml"]:
    codec = {".yaml": "yaml", ".yml": "yaml", ".json": "json", ".toml": "toml"}.get(path.suffix.lower())
    if codec is None:
        raise ValueError(f"Unsupported profile extension {path.suffix!r}.")
    return codec  # type: ignore[return-value]


def _entry_name(entry: Mapping[str, Any]) -> str:
    if entry.get("name"):
        return str(entry["name"])
    src = str(entry.get("source") or "")
    if src.startswith("path:"):
        return Path(src[5:].strip()).expanduser().name
    if src.startswith("github:"):
        _, repo, _, subdir = _parse_github_source_parts(src)
        return Path(subdir).name if subdir else repo
    if src.startswith("pypi:"):
        return canonicalize_name(Requirement(src[5:].strip()).name)
    if manifest := str(entry.get("manifest") or ""):
        p = Path(manifest).expanduser()
        return p.parent.name if p.name.startswith("mactrl-plugin.") else p.stem
    return ""


def _cache_root_from_doc(doc: Mapping[str, Any]) -> Path:
    return core_cache_dir(explicit=str(doc.get("cache_dir") or "").strip() or None) / "plugins"


def _entry_aliases(entry: Mapping[str, Any], *, profile_dir: Path, cache_root: Path) -> tuple[str, set[str]]:
    slug, explicit = _entry_name(entry), str(entry.get("name") or "").strip()
    obs = observe_plugin_source(entry, _source_roots(profile_dir, cache_root, resolve_source_dir()),
                                purpose="identity", manifest_loader=load_plugin_manifest_file)
    manifest_name = obs.name if (obs.status == "ready" and obs.name) else None
    aliases = {x for x in (slug, explicit, manifest_name) if x}
    label = explicit or manifest_name or slug
    return (f"{label} ({slug})" if (slug and label != slug) else (label or "<unnamed>")), aliases


def _match_plugin_index(plugins: Sequence[Any], query: str, *, profile_path: Path, cache_root: Path) -> tuple[int, str]:
    profile_dir = profile_path.expanduser().absolute().parent
    matches = [
        (idx, display) for idx, item in enumerate(plugins) if isinstance(item, Mapping)
        for display, aliases in (_entry_aliases(item, profile_dir=profile_dir, cache_root=cache_root),) if query in aliases
    ]
    if not matches:
        raise ValueError(f"Plugin {query!r} not found in {profile_path}.")
    if len(matches) > 1:
        raise ValueError(
            f"Ambiguous plugin name {query!r} matches multiple entries in {profile_path}: "
            f"{', '.join(d for _, d in matches)}; specify a unique plugin name or repo slug."
        )
    idx = matches[0][0]
    return idx, _entry_name(plugins[idx]) or query


def edit_plugin_profile(
    profile_path: Path, mutator: Callable[[list[Any], Path], tuple[list[Any], dict[str, Any]]],
) -> dict[str, Any]:
    """Read, apply ``mutator(plugins, cache_root)``, and CAS-commit a profile's ``plugins`` list."""
    store = ResourceStore(ResourceSpec(path=profile_path, codec=_profile_codec(profile_path)))
    rev = store.read()
    doc = dict(rev.value)
    plugins = [dict(item) if isinstance(item, Mapping) else item for item in (doc.get("plugins") or [])]
    doc["plugins"], outcome = mutator(plugins, _cache_root_from_doc(doc))
    store.save(doc, expected_rev=rev.rev)
    return outcome


def add_plugin_to_profile(profile_path: Path, source: str, *, name: str | None = None, module: str | None = None) -> dict[str, Any]:
    """Validate and add a single-source or concise monorepo-name plugin entry to the profile file."""
    cleaned = source.strip()
    is_concise = not cleaned.startswith(("path:", "github:", "pypi:")) and _NAME_RE.fullmatch(cleaned) is not None
    spec = PluginLoadSpec(name=name or cleaned, module=module) if is_concise else PluginLoadSpec(source=cleaned, name=name, module=module)
    target_name = _derive_fallback_plugin_name(spec)

    def _mutate(plugins: list[Any], _cache_root: Path) -> tuple[list[Any], dict[str, Any]]:
        if any(_entry_name(item) == target_name for item in plugins if isinstance(item, Mapping)):
            raise ValueError(f"Plugin {target_name!r} is already declared in {profile_path}.")
        entry: dict[str, Any] = ({"source": spec.source, **({"name": name} if name is not None else {})}
                                 if spec.source is not None else {"name": target_name})
        if module is not None:
            entry["module"] = module
        plugins.append(entry)
        return plugins, {"action": "added", "name": target_name, "source": spec.source or f"monorepo:{target_name}", "module": module}

    return edit_plugin_profile(profile_path, _mutate)


def remove_plugin_from_profile(profile_path: Path, name: str) -> dict[str, Any]:
    """Remove a plugin entry matching manifest `name` or profile slug from the profile file."""
    def _mutate(plugins: list[Any], cache_root: Path) -> tuple[list[Any], dict[str, Any]]:
        idx, slug = _match_plugin_index(plugins, name, profile_path=profile_path, cache_root=cache_root)
        return [item for i, item in enumerate(plugins) if i != idx], {"action": "removed", "name": name, "slug": slug}

    return edit_plugin_profile(profile_path, _mutate)


def set_plugin_enabled_in_profile(profile_path: Path, name: str, *, enabled: bool) -> dict[str, Any]:
    """Toggle `enabled` on a plugin entry matching manifest `name` or profile slug in the profile file."""
    def _mutate(plugins: list[Any], cache_root: Path) -> tuple[list[Any], dict[str, Any]]:
        idx, slug = _match_plugin_index(plugins, name, profile_path=profile_path, cache_root=cache_root)
        plugins[idx]["enabled"] = enabled
        return plugins, {"action": "enabled" if enabled else "disabled", "name": name, "slug": slug, "enabled": enabled}

    return edit_plugin_profile(profile_path, _mutate)


def _resolved_plugins_for(profile: Any) -> ResolvedPlugins | None:
    try:
        return resolve_profile_plugins(profile)
    except (OSError, ValueError):
        return None


def _write_declared_mcp_json(profile: Any, mcp_servers: Mapping[str, Mapping[str, Any]]) -> Path | None:
    state_raw = getattr(profile, "state_dir", None)
    if not state_raw:
        return None
    target = core_state_dir(explicit=str(state_raw)) / DECLARED_MCP_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(dict(mcp_servers), indent=2, sort_keys=True) + "\n").encode("utf-8")
    write_file_locked(target, payload, mode="atomic", file_mode=0o600)
    return target


def _retired_roots_for(profile: Any) -> list[Path]:
    raw_roots = getattr(profile, "console_script_retired_roots", None) or ()
    if not raw_roots:
        return []
    return [
        Path(os.path.normpath(str(Path(expand_placeholders(str(root), profile)).expanduser())))
        for root in raw_roots
    ]


def _is_under_any(path: Path, roots: Sequence[Path]) -> bool:
    norm = Path(os.path.normpath(str(path)))
    for root in roots:
        try:
            norm.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _retired_binary_path(binary: str, retired_roots: Sequence[Path]) -> Path | None:
    expanded = os.path.expanduser(binary)
    candidate: Path | None
    if "/" in expanded:
        candidate = Path(expanded)
    else:
        found = shutil.which(expanded, path=effective_search_path())
        if found:
            candidate = Path(found)
        else:
            local_link = Path.home() / ".local" / "bin" / expanded
            candidate = local_link if local_link.is_symlink() else None
    if candidate is None:
        return None
    if candidate.is_symlink():
        raw = os.readlink(candidate)
        target = Path(raw) if Path(raw).is_absolute() else candidate.parent / raw
        if _is_under_any(target, retired_roots):
            return candidate
    if _is_under_any(candidate, retired_roots):
        return candidate
    return None


def _managed_uv_binary(binary: str) -> tuple[str | None, Path | None]:
    from mpcli.toolchains.python import _latest_installed_bin

    managed_bin = _latest_installed_bin(Path.home() / ".local" / "share" / "uv" / "python")
    if managed_bin is None:
        return None, None
    name = Path(os.path.expanduser(binary)).name
    candidate = managed_bin / name
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate), managed_bin
    return None, None


@dataclass(frozen=True)
class PreparedInvocation:
    """Expanded argv, environment, and installation probe status for an external executable hook."""

    installed: bool
    probe_bin: str
    argv: tuple[str, ...]
    env: dict[str, str]
    resolved: ResolvedPlugins | None = None
    extra_vars: Mapping[str, str] = ()  # type: ignore[assignment]
    plugin_dirs: Mapping[str, str] = ()  # type: ignore[assignment]


def prepare_invocation(
    raw_argv: Sequence[str], profile: Any, *, when_installed: str | None = None,
    spec_env: Mapping[str, str] = (), extra_vars: Mapping[str, str] | None = None,  # type: ignore[assignment]
    resolved: ResolvedPlugins | None = None, build_env: bool = True,
) -> PreparedInvocation:
    """Expand placeholders/env once and probe installation for external phases, commands, inventory, and completion."""
    resolved_plugins = resolved if resolved is not None else _resolved_plugins_for(profile)
    plugin_dirs = resolved_plugins.plugin_dirs if resolved_plugins is not None else {}
    merged_vars = {**{f"plugin_dir:{k}": v for k, v in plugin_dirs.items()}, **(extra_vars or {})}
    argv = expand_argv(raw_argv, profile, extra_vars=merged_vars)
    installed, probe_bin = _check_binary(when_installed, argv, profile)
    env = expand_env(dict(spec_env), profile, extra_vars=merged_vars, plugin_dirs=plugin_dirs) if build_env else {}
    return PreparedInvocation(installed, probe_bin, tuple(argv), env, resolved_plugins, merged_vars, plugin_dirs)


def run_external_phase(
    spec: ExternalPhaseSpec, profile: Any, *, dry_run: bool = False,
    runner: Runner | None = None, resolved: ResolvedPlugins | None = None,
) -> PhaseResult:
    """Execute one profile-declared external phase and normalize its output into a PhaseResult."""
    prep = prepare_invocation(spec.argv, profile, when_installed=spec.when_installed, spec_env=spec.env, resolved=resolved, build_env=False)
    argv, installed, managed_bin_dir = list(prep.argv), prep.installed, None
    if dry_run and (retired_roots := _retired_roots_for(profile)):
        if (retired_hit := _retired_binary_path(argv[0], retired_roots)) is not None:
            replacement, managed_bin_dir = _managed_uv_binary(argv[0])
            if replacement is None:
                return PhaseResult(
                    name=spec.name, status="skipped",
                    message=f"{argv[0]} points to a retired legacy path ({retired_hit}); awaiting python phase takeover.",
                    actions=(f"relink {Path(argv[0]).name} during python phase before running {spec.name}",), exit_code=0,
                )
            argv, installed = [replacement, *argv[1:]], True
    if not installed:
        return PhaseResult(name=spec.name, status="skipped" if spec.optional else "not_installed",
                           message=f"{prep.probe_bin} is not installed.", exit_code=0 if spec.optional else 1)
    full_argv = [
        *argv,
        *(expand_argv(spec.dry_run_args, profile, extra_vars=prep.extra_vars) if (dry_run and spec.dry_run_args) else ()),
        *(expand_argv(spec.json_args, profile, extra_vars=prep.extra_vars) if spec.json_args else ()),
    ]
    env = expand_env(spec.env, profile, extra_vars=prep.extra_vars, plugin_dirs=prep.plugin_dirs)
    temp_mcp_json_path: Path | None = None
    if prep.resolved is not None and prep.resolved.plugins and (
        any(p.mcp_servers for p in prep.resolved.plugins) or spec.name.endswith("-mcp")
    ):
        if dry_run:
            payload = (json.dumps(dict(prep.resolved.mcp_servers), indent=2, sort_keys=True) + "\n").encode("utf-8")
            with tempfile.NamedTemporaryFile(mode="wb", prefix="mactrl-declared-mcp-", suffix=".json", delete=False) as tmp:
                tmp.write(payload)
                temp_mcp_json_path = Path(tmp.name)
            os.chmod(temp_mcp_json_path, 0o600)
            env["MACTRL_DECLARED_MCP_JSON"] = str(temp_mcp_json_path)
        elif (mcp_json_path := _write_declared_mcp_json(profile, prep.resolved.mcp_servers)) is not None:
            env["MACTRL_DECLARED_MCP_JSON"] = str(mcp_json_path)
    if managed_bin_dir is not None:
        env["PATH"] = os.pathsep.join([str(managed_bin_dir), env.get("PATH", "")])
    run = system_runner if runner is None else runner
    try:
        try:
            proc = run(full_argv, env=env, capture=True, timeout=spec.timeout_s)
        except OSError as exc:
            return PhaseResult(name=spec.name, status="failed", message=f"{type(exc).__name__}: {exc}", exit_code=1)
    finally:
        if temp_mcp_json_path is not None:
            temp_mcp_json_path.unlink(missing_ok=True)
    stdout = proc.stdout.decode("utf-8", errors="replace").strip()
    if stdout:
        try:
            payload = json.loads(stdout)
        except ValueError:
            payload = None
        if isinstance(payload, dict) and ("status" in payload or "ok" in payload):
            coerced = coerce_result(spec.name, payload)
            if proc.timed_out:
                return PhaseResult(name=spec.name, status="failed", message=describe_failure(proc), exit_code=124)
            if proc.returncode not in (0, None) and not coerced.failed:
                return coerced.model_copy(update={"status": "failed", "exit_code": proc.returncode})
            return coerced
    if succeeded(proc):
        return PhaseResult(name=spec.name, status="ok", message=stdout.splitlines()[-1][:200] if stdout else "")
    code = 124 if proc.timed_out else (proc.returncode if isinstance(proc.returncode, int) and proc.returncode > 0 else 1)
    return PhaseResult(name=spec.name, status="failed", message=describe_failure(proc), exit_code=code)


def run_external_command(
    name: str, spec: ExternalCommandSpec, profile: Any, extra_argv: Sequence[str], *,
    runner: Runner | None = None, resolved: ResolvedPlugins | None = None,
) -> int:
    """Execute one profile-declared external command, returning its exit code (3 if binary is absent)."""
    prep = prepare_invocation(spec.argv, profile, when_installed=spec.when_installed, spec_env=spec.env, resolved=resolved)
    if not prep.installed:
        import typer

        typer.echo(f"Error: {name}: {prep.probe_bin} is not installed.", err=True)
        return 3
    try:
        proc = (system_runner if runner is None else runner)([*prep.argv, *extra_argv], env=prep.env, capture=False)
    except OSError as exc:
        import typer

        typer.echo(f"Error: {name}: {exc}", err=True)
        return 1
    if proc.timed_out:
        return 124
    return 1 if proc.returncode is None else (128 - proc.returncode if proc.returncode < 0 else proc.returncode)


def run_external_inventory(
    spec: ExternalInventorySpec, profile: Any, *, runner: Runner | None = None, resolved: ResolvedPlugins | None = None,
) -> dict[str, Any] | None:
    """Invoke one profile-declared external inventory provider and parse its JSON dict, or None if absent."""
    prep = prepare_invocation(spec.argv, profile, when_installed=spec.when_installed, resolved=resolved)
    if not prep.installed:
        return None
    proc = (system_runner if runner is None else runner)(list(prep.argv), env=prep.env, capture=True, timeout=120.0)
    if not succeeded(proc):
        raise RuntimeError(describe_failure(proc))
    raw = proc.stdout.decode("utf-8", errors="replace").strip()
    if not raw:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Inventory provider {spec.name!r} returned non-object JSON.")
    return data


def discover_manifest(executable: str, *, runner: Runner | None = None) -> dict[str, Any]:
    """Run `[executable, "--wrapper-manifest"]` and validate its schema_version == 1 JSON manifest."""
    if not executable or "\0" in executable:
        raise ValueError("Executable name must be nonempty and contain no NUL bytes.")
    run = system_runner if runner is None else runner
    if runner is None and not is_binary_installed(executable):
        raise FileNotFoundError(f"Executable {executable!r} is not installed.")
    proc = run([executable, "--wrapper-manifest"], capture=True, timeout=30.0)
    if not succeeded(proc):
        raise RuntimeError(f"Manifest discovery failed: {describe_failure(proc)}")
    text = proc.stdout.decode("utf-8", errors="replace").strip()
    try:
        manifest = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"Invalid JSON from `{executable} --wrapper-manifest`: {exc}") from None
    return _validate_manifest_dict(manifest, label=f"`{executable} --wrapper-manifest`")


@dataclass(frozen=True)
class IgnoredPhaseEdge:
    """An anchor edge referencing a phase that is not present in the merged phase set."""

    phase: str
    direction: Literal["after", "before"]
    target: str


@dataclass(frozen=True)
class PhaseOrderPlan:
    """Resolved phase execution order together with any ignored soft edges to unloaded phases."""

    phases: tuple[PhaseSpec | ExternalPhaseSpec, ...]
    ignored_edges: tuple[IgnoredPhaseEdge, ...] = ()


def _extract_cycle_nodes(exc: graphlib.CycleError) -> list[str]:
    cycle = exc.args[1] if len(exc.args) > 1 and isinstance(exc.args[1], (list, tuple)) else ()
    seen: set[str] = set()
    ordered: list[str] = []
    for node in cycle:
        name = str(node)
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered


def plan_phase_order(
    builtin: Sequence[PhaseSpec],
    external: Sequence[ExternalPhaseSpec],
) -> PhaseOrderPlan:
    """Resolve built-in and external phases using stdlib `graphlib.TopologicalSorter`.

    Edges pointing to phases not present in `builtin` or `external` are ignored (soft)
    and returned in `PhaseOrderPlan.ignored_edges`. Duplicate phase names and real
    cycles raise `ValueError`. Tie-breaking uses pure integer slot bounds against the
    built-in chain followed by declaration order (zero floats).
    """
    all_specs: list[PhaseSpec | ExternalPhaseSpec] = [*builtin, *external]
    by_name: dict[str, PhaseSpec | ExternalPhaseSpec] = {}
    order_index: dict[str, int] = {}
    for idx, spec in enumerate(all_specs):
        if spec.name in by_name:
            raise ValueError(f"Duplicate phase name: {spec.name!r}.")
        by_name[spec.name] = spec
        order_index[spec.name] = idx

    # Build predecessor sets for graphlib.TopologicalSorter (preds[v] contains u for u -> v).
    preds: dict[str, set[str]] = {name: set() for name in by_name}
    succs: dict[str, set[str]] = {name: set() for name in by_name}

    def add_edge(u: str, v: str) -> None:
        if u not in preds[v]:
            preds[v].add(u)
            succs[u].add(v)

    for prev_spec, next_spec in zip(builtin, builtin[1:]):
        add_edge(prev_spec.name, next_spec.name)

    ignored: list[IgnoredPhaseEdge] = []
    for spec in external:
        for anchor in spec.after:
            if anchor in by_name:
                add_edge(anchor, spec.name)
            else:
                ignored.append(IgnoredPhaseEdge(phase=spec.name, direction="after", target=anchor))
        for anchor in spec.before:
            if anchor in by_name:
                add_edge(spec.name, anchor)
            else:
                ignored.append(IgnoredPhaseEdge(phase=spec.name, direction="before", target=anchor))

    # Validate acyclicity and obtain a topological pass via stdlib graphlib.TopologicalSorter.
    topo_check = graphlib.TopologicalSorter({name: sorted(deps) for name, deps in preds.items()})
    try:
        topo_order = list(topo_check.static_order())
    except graphlib.CycleError as exc:
        stuck = _extract_cycle_nodes(exc)
        detail = ", ".join(stuck) if stuck else "unknown cycle"
        raise ValueError(f"Cycle detected in phase ordering anchors involving: {detail}.") from None

    # Compute exact integer slot bounds relative to the built-in chain (no floats).
    builtin_idx = {spec.name: idx for idx, spec in enumerate(builtin)}
    builtin_count = len(builtin)

    lower_bound: dict[str, int] = {name: builtin_idx.get(name, -1) for name in by_name}
    for node in topo_order:
        cur = lower_bound[node]
        for nxt in succs[node]:
            if cur > lower_bound[nxt]:
                lower_bound[nxt] = cur

    upper_bound: dict[str, int] = {name: builtin_idx.get(name, builtin_count) for name in by_name}
    for node in reversed(topo_order):
        cur = upper_bound[node]
        for prev in preds[node]:
            if cur < upper_bound[prev]:
                upper_bound[prev] = cur

    # Deterministic tie-break key: (slot, tier, canonical_phase_name).
    # Built-in phase i sits at (i, 1); external phases anchored after i sit at (i, 2) so they
    # execute right after i before built-in i+1; external phases anchored only before j sit at
    # (j, 0) so they execute right before j; unanchored external phases sit at (builtin_count, 2).
    # Breaking ties lexically by canonical phase name guarantees plugin declaration order never alters sync order (D-06).
    priority: dict[str, tuple[int, int, str]] = {}
    for name in by_name:
        if name in builtin_idx:
            priority[name] = (builtin_idx[name], 1, name)
        elif lower_bound[name] >= 0:
            priority[name] = (lower_bound[name], 2, name)
        elif upper_bound[name] < builtin_count:
            priority[name] = (upper_bound[name], 0, name)
        else:
            priority[name] = (builtin_count, 2, name)

    sorter = graphlib.TopologicalSorter({name: sorted(deps) for name, deps in preds.items()})
    sorter.prepare()
    ready_heap: list[tuple[tuple[int, int, str], str]] = []
    ordered: list[PhaseSpec | ExternalPhaseSpec] = []
    while sorter.is_active():
        for name in sorter.get_ready():
            heapq.heappush(ready_heap, (priority[name], name))
        _, current = heapq.heappop(ready_heap)
        ordered.append(by_name[current])
        sorter.done(current)

    return PhaseOrderPlan(phases=tuple(ordered), ignored_edges=tuple(ignored))
