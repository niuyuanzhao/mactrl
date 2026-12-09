"""Generic config-driven external plugin protocol and multi-manager composition for `macctl`.

External tools are declared purely in the user's profile (`plugins`, `external_phases`,
`external_commands`, `external_inventory`) or discovered via `<bin> --wrapper-manifest`.
Loading a plugin merges (deduplicated in memory, without mutating base user files) its
dependencies across Homebrew, Python (`uv`), npm, and Cargo alongside its phases, commands,
and inventory providers. Nothing in `mpcli` hardcodes external product names or imports.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import graphlib
import heapq
import importlib.metadata as importlib_metadata
import json
import os
from pathlib import Path
import platform
import re
import shutil
import sys
import tempfile
from typing import Any, Literal

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
import yaml

from mpcore.fs import ensure_local, write_file_locked
from mpcore.launchd import ServiceSpec
from mpcore.paths import cache_dir as core_cache_dir, plugin_cache_dir, profile_env_vars, state_dir as core_state_dir
from mpcore.resource import ResourceSpec, ResourceStore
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


class ExternalPhaseSpec(BaseModel):
    """Profile-declared external sync phase invoked as a subprocess."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    name: str
    kind: PhaseKind = "step"
    title: str = ""
    argv: list[str]
    when_installed: str | None = None
    after: tuple[str, ...] = ()
    before: tuple[str, ...] = ()
    dry_run_args: list[str] = Field(default_factory=lambda: ["--dry-run"])
    json_args: list[str] = Field(default_factory=lambda: ["--json"])
    optional: bool = True
    env: dict[str, str] = Field(default_factory=dict)
    timeout_s: float = Field(default=1800.0, gt=0)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return _validate_identifier(value, "Phase name")

    @field_validator("argv")
    @classmethod
    def _argv(cls, value: list[str]) -> list[str]:
        return _validate_argv(value)

    @field_validator("dry_run_args", "json_args")
    @classmethod
    def _flag_args(cls, value: list[str]) -> list[str]:
        return _validate_argv(value, allow_empty=True)

    @field_validator("when_installed")
    @classmethod
    def _optional_str(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or "\0" in value):
            raise ValueError("Value must be nonempty and contain no NUL bytes.")
        return value

    @field_validator("after", mode="before")
    @classmethod
    def _after_anchors(cls, value: Any) -> tuple[str, ...]:
        return _normalize_phase_anchors(value, field_name="after")

    @field_validator("before", mode="before")
    @classmethod
    def _before_anchors(cls, value: Any) -> tuple[str, ...]:
        return _normalize_phase_anchors(value, field_name="before")

    @field_validator("env")
    @classmethod
    def _env(cls, value: dict[str, str]) -> dict[str, str]:
        return _validate_env(value)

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


class ExternalCommandSpec(BaseModel):
    """Profile-declared external CLI command forwarded through `mactrl update <name>` or `mactrl run <name>`."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    argv: list[str]
    when_installed: str | None = None
    description: str = ""
    completion_argv: list[str] | None = None
    subcommand_completion_argv: dict[str, list[str]] = Field(default_factory=dict)
    env: dict[str, str] = Field(default_factory=dict)

    @field_validator("argv")
    @classmethod
    def _argv(cls, value: list[str]) -> list[str]:
        return _validate_argv(value)

    @field_validator("completion_argv")
    @classmethod
    def _completion_argv(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else _validate_argv(value)

    @field_validator("subcommand_completion_argv")
    @classmethod
    def _subcommand_completion_argv(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        return {key: _validate_argv(argv) for key, argv in value.items()}

    @field_validator("when_installed")
    @classmethod
    def _when(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or "\0" in value):
            raise ValueError("when_installed must be nonempty and contain no NUL bytes.")
        return value

    @field_validator("env")
    @classmethod
    def _env(cls, value: dict[str, str]) -> dict[str, str]:
        return _validate_env(value)


class ExternalInventorySpec(BaseModel):
    """Profile-declared external inventory provider returning JSON sections for `macctl list`."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    name: str
    argv: list[str]
    when_installed: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return _validate_identifier(value, "Inventory name")

    @field_validator("argv")
    @classmethod
    def _argv(cls, value: list[str]) -> list[str]:
        return _validate_argv(value)

    @field_validator("when_installed")
    @classmethod
    def _when(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or "\0" in value):
            raise ValueError("when_installed must be nonempty and contain no NUL bytes.")
        return value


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


def _default_brew_prefix() -> str:
    return (
        os.environ.get("MACTRL_BREW_PREFIX")
        or os.environ.get("MACOS_PLATFORM_BREW_PREFIX")
        or ("/opt/homebrew" if platform.machine() == "arm64" else "/usr/local")
    )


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
    brew_bin = str(Path(_default_brew_prefix()) / "bin")
    brew_sbin = str(Path(_default_brew_prefix()) / "sbin")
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
        "brew_prefix": _default_brew_prefix(),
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


def _substitute_vars(text: str, variables: Mapping[str, str]) -> str:
    if not variables or "{" not in text:
        return text

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        return variables[key] if key in variables else match.group(0)

    return _PLACEHOLDER_RE.sub(replace, text)


def expand_placeholders(text: str, profile: Any, *, extra_vars: Mapping[str, str] | None = None) -> str:
    """Replace `{home}`, `{local_bin}`, `{python}`, `{anchor}`, `{brew_prefix}`, `{profile_dir}`, `{config_dir}`, `{profile}`, `{state_dir}`, `{cache_dir}`, `{source_dir}`, `{plugin_dir:<name>}`, and `extra_vars`."""
    values = _placeholders(profile)
    if extra_vars:
        # Expand profile placeholders inside extra_vars values too so nested templates resolve cleanly.
        expanded_extra = {key: _substitute_vars(val, values) for key, val in extra_vars.items()}
        values = {**values, **expanded_extra}
    return _substitute_vars(text, values)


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


def load_plugin_manifest_file(
    path: Path,
    *,
    mactrl_version: str | None = None,
    core_version: str | None = None,
) -> dict[str, Any]:
    """Load and validate a schema_version=1 or 2 plugin manifest from a YAML or JSON file."""
    resolved = path.expanduser()
    ensure_local(resolved)
    text = resolved.read_text(encoding="utf-8")
    suffix = resolved.suffix.lower()
    if suffix == ".json":
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"Invalid JSON plugin manifest {resolved}: {exc}") from None
    elif suffix in (".yaml", ".yml"):
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ValueError(f"Invalid YAML plugin manifest {resolved}: {exc}") from None
    else:
        raise ValueError(f"Unsupported plugin manifest format {resolved.suffix!r}; expected .yaml, .yml, or .json.")
    return _validate_manifest_dict(
        data,
        label=str(resolved),
        mactrl_version=mactrl_version,
        core_version=core_version,
    )


def _apply_plugin_vars_to_phase(
    spec: ExternalPhaseSpec,
    *,
    variables: Mapping[str, str],
    extra_env: Mapping[str, str],
) -> ExternalPhaseSpec:
    merged_env = {**spec.env, **extra_env}
    return spec.model_copy(
        update={
            "argv": [_substitute_vars(item, variables) for item in spec.argv],
            "when_installed": (
                _substitute_vars(spec.when_installed, variables) if spec.when_installed is not None else None
            ),
            "dry_run_args": [_substitute_vars(item, variables) for item in spec.dry_run_args],
            "json_args": [_substitute_vars(item, variables) for item in spec.json_args],
            "env": {key: _substitute_vars(val, variables) for key, val in merged_env.items()},
        }
    )


def _apply_plugin_vars_to_command(
    spec: ExternalCommandSpec,
    *,
    variables: Mapping[str, str],
    extra_env: Mapping[str, str],
) -> ExternalCommandSpec:
    merged_env = {**spec.env, **extra_env}
    return spec.model_copy(
        update={
            "argv": [_substitute_vars(item, variables) for item in spec.argv],
            "when_installed": (
                _substitute_vars(spec.when_installed, variables) if spec.when_installed is not None else None
            ),
            "completion_argv": (
                [_substitute_vars(item, variables) for item in spec.completion_argv]
                if spec.completion_argv is not None
                else None
            ),
            "subcommand_completion_argv": {
                key: [_substitute_vars(item, variables) for item in argv]
                for key, argv in spec.subcommand_completion_argv.items()
            },
            "env": {key: _substitute_vars(val, variables) for key, val in merged_env.items()},
        }
    )


def _apply_plugin_vars_to_inventory(
    spec: ExternalInventorySpec,
    *,
    variables: Mapping[str, str],
) -> ExternalInventorySpec:
    return spec.model_copy(
        update={
            "argv": [_substitute_vars(item, variables) for item in spec.argv],
            "when_installed": (
                _substitute_vars(spec.when_installed, variables) if spec.when_installed is not None else None
            ),
        }
    )


def _phase_from_manifest_entry(raw: Mapping[str, Any]) -> ExternalPhaseSpec | None:
    if not isinstance(raw, Mapping) or not raw.get("argv"):
        return None
    raw_kind = str(raw.get("kind") or "step")
    kind = _KIND_ALIASES.get(raw_kind, raw_kind)
    if kind not in _VALID_KINDS:
        kind = "step"
    payload: dict[str, Any] = {
        "name": raw["name"],
        "kind": kind,
        "title": raw.get("title") or raw.get("description") or "",
        "argv": list(raw["argv"]),
    }
    for key in ("when_installed", "after", "before", "dry_run_args", "json_args", "optional", "env", "timeout_s"):
        if key in raw and raw[key] is not None:
            payload[key] = raw[key]
    return ExternalPhaseSpec.model_validate(payload)


def _command_from_manifest_entry(raw: Mapping[str, Any]) -> ExternalCommandSpec | None:
    if not isinstance(raw, Mapping) or not raw.get("argv"):
        return None
    payload: dict[str, Any] = {"argv": list(raw["argv"])}
    for key in ("when_installed", "description", "completion_argv", "subcommand_completion_argv", "env"):
        if key in raw and raw[key] is not None:
            payload[key] = raw[key]
    return ExternalCommandSpec.model_validate(payload)


def _inventory_from_manifest_entry(raw: Mapping[str, Any]) -> ExternalInventorySpec | None:
    if not isinstance(raw, Mapping) or not raw.get("argv") or not raw.get("name"):
        return None
    payload: dict[str, Any] = {"name": raw["name"], "argv": list(raw["argv"])}
    if raw.get("when_installed") is not None:
        payload["when_installed"] = raw["when_installed"]
    return ExternalInventorySpec.model_validate(payload)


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


def _parse_github_source(source: str) -> tuple[str, str, str]:
    owner, repo, ref, _ = _parse_github_source_parts(source)
    return owner, repo, ref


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


def _discover_installed_pypi_manifest(
    dist_name: str,
    *,
    mactrl_version: str | None = None,
    core_version: str | None = None,
) -> dict[str, Any] | None:
    try:
        dist = importlib_metadata.distribution(dist_name)
    except importlib_metadata.PackageNotFoundError:
        return None
    for rel in dist.files or ():
        if rel.name in ("mactrl-plugin.yaml", "mactrl-plugin.yml", "mactrl-plugin.json"):
            located = Path(str(dist.locate_file(rel)))
            if located.is_file():
                try:
                    return load_plugin_manifest_file(
                        located, mactrl_version=mactrl_version, core_version=core_version
                    )
                except (OSError, ValueError):
                    return None
    return None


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


def _read_pyproject(pkg_dir: Path) -> dict[str, Any] | None:
    pyproject = pkg_dir / "pyproject.toml"
    if not pyproject.is_file():
        return None
    import tomllib

    ensure_local(pyproject)
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _monorepo_package_index(repo_root: Path) -> dict[str, Path]:
    """Map canonical distribution names in ``<repo_root>/packages/**`` to their package directories."""
    packages_root = repo_root / "packages"
    if not packages_root.is_dir():
        return {}
    index: dict[str, Path] = {}
    candidates: list[Path] = []
    for child in sorted(packages_root.iterdir()):
        if not child.is_dir():
            continue
        if (child / "pyproject.toml").is_file():
            candidates.append(child)
        elif child.name == "integrations":
            for nested in sorted(child.iterdir()):
                if nested.is_dir() and (nested / "pyproject.toml").is_file():
                    candidates.append(nested)
    for pkg_dir in candidates:
        meta = _read_pyproject(pkg_dir)
        if not meta:
            continue
        proj_name = str((meta.get("project") or {}).get("name") or "").strip()
        if proj_name:
            index[canonicalize_name(proj_name)] = pkg_dir.resolve()
    return index


def _resolve_monorepo_plugin_dir(source_dir: Path, plugin_name: str) -> Path | None:
    """Resolve a concise plugin name under ``<source_dir>/packages``."""
    packages_root = source_dir / "packages"
    if not packages_root.is_dir():
        return None
    candidate_dirs: list[Path] = []
    for direct in (packages_root / plugin_name, packages_root / "integrations" / plugin_name):
        if direct.is_dir() and ((direct / "mactrl-plugin.yaml").is_file() or (direct / "pyproject.toml").is_file()):
            return direct.resolve()
    for child in sorted(packages_root.iterdir()):
        if not child.is_dir():
            continue
        if (child / "mactrl-plugin.yaml").is_file() or (child / "pyproject.toml").is_file():
            candidate_dirs.append(child)
        if child.name == "integrations":
            for nested in sorted(child.iterdir()):
                if nested.is_dir() and ((nested / "mactrl-plugin.yaml").is_file() or (nested / "pyproject.toml").is_file()):
                    candidate_dirs.append(nested)
    for pkg_dir in candidate_dirs:
        manifest_path = pkg_dir / "mactrl-plugin.yaml"
        if manifest_path.is_file():
            try:
                raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError):
                raw = None
            if isinstance(raw, Mapping) and str(raw.get("name") or "").strip() == plugin_name:
                return pkg_dir.resolve()
        meta = _read_pyproject(pkg_dir)
        if meta:
            proj_name = str((meta.get("project") or {}).get("name") or "").strip()
            if proj_name and canonicalize_name(proj_name) == canonicalize_name(plugin_name):
                return pkg_dir.resolve()
    return None


def _resolve_monorepo_transitive_python_reqs(
    plugin_dir: Path,
    direct_reqs: Sequence[str],
    *,
    repo_root: Path,
) -> list[str]:
    """Auto-wire transitive internal monorepo Python dependencies as ``<dist> @ file://...`` (P-04, P-05)."""
    pkg_index = _monorepo_package_index(repo_root)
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

    def _sub(val: Any) -> Any:
        if isinstance(val, str):
            return _substitute_vars(val, variables)
        if isinstance(val, list):
            return [_sub(item) for item in val]
        if isinstance(val, dict):
            return {k: _sub(v) for k, v in val.items()}
        return val

    require_paths: list[str] = []
    if isinstance(raw_require_paths, list):
        for item in raw_require_paths:
            if isinstance(item, str) and item.strip():
                require_paths.append(_substitute_vars(item.strip(), variables))

    substituted = _sub(payload)
    spec = ServiceSpec.model_validate(substituted)
    return PluginServiceSpec(
        spec=spec,
        owner=owner,
        module=effective_module,
        anchored=anchored,
        require_paths=tuple(require_paths),
    )


def _parse_uninstall_entries(raw_uninstall: Any, *, variables: Mapping[str, str]) -> tuple[tuple[str, ...], ...]:
    if not isinstance(raw_uninstall, list):
        return ()
    steps: list[tuple[str, ...]] = []
    for item in raw_uninstall:
        if isinstance(item, list):
            argv = _validate_argv([_substitute_vars(str(tok), variables) for tok in item])
            steps.append(tuple(argv))
        elif isinstance(item, Mapping) and isinstance(item.get("argv"), list):
            argv = _validate_argv([_substitute_vars(str(tok), variables) for tok in item["argv"]])
            steps.append(tuple(argv))
    return tuple(steps)


def _load_one_plugin(
    spec: PluginLoadSpec,
    *,
    enabled_modules: set[str],
    profile_dir: Path | None,
    cache_root: Path | None = None,
    source_dir: Path | None = None,
    mactrl_version: str | None = None,
    core_version: str | None = None,
) -> LoadedPlugin:
    active = spec.enabled and (spec.module is None or spec.module in enabled_modules)
    manifest_data: dict[str, Any] = {}
    source_label = spec.source or (spec.name or "inline")
    plugin_dir: str | None = None
    plugin_cache_checkout: str | None = None
    effective_python_source: str | dict[str, str] | None = spec.python_source
    status: PluginStatus = "active" if active else "inactive"
    extra_python_reqs: list[str] = []

    if not active:
        # Never touch disk or crash when a plugin is disabled or gated off.
        plugin_name = _derive_fallback_plugin_name(spec)
        if spec.manifest is not None and source_label == "inline":
            source_label = str(Path(spec.manifest).expanduser())
        return LoadedPlugin(
            name=plugin_name,
            slug=plugin_name,
            active=False,
            status="inactive",
            source=source_label,
            module=spec.module,
        )

    def _load_dir_payload(target_dir: Path, *, fallback_repo_name: str | None = None) -> bool:
        nonlocal manifest_data, plugin_dir, effective_python_source
        manifest_path = target_dir / "mactrl-plugin.yaml"
        if manifest_path.is_file():
            plugin_dir = str(target_dir)
            manifest_data = load_plugin_manifest_file(
                manifest_path, mactrl_version=mactrl_version, core_version=core_version
            )
            if effective_python_source is None:
                effective_python_source = f"file://{target_dir}"
            return True
        if (target_dir / "pyproject.toml").is_file():
            meta = _read_pyproject(target_dir) or {}
            proj_name = str((meta.get("project") or {}).get("name") or fallback_repo_name or target_dir.name)
            plugin_dir = str(target_dir)
            manifest_data = {"schema_version": 1, "name": proj_name, "distribution": proj_name}
            if not spec.requires.python:
                extra_python_reqs.append(f"{proj_name} @ file://{target_dir}")
            if effective_python_source is None:
                effective_python_source = f"file://{target_dir}"
            return True
        return False

    if spec.source is not None:
        if spec.source.startswith("path:"):
            raw_dir = spec.source[5:].strip()
            target_dir = Path(raw_dir).expanduser()
            if not target_dir.is_absolute() and profile_dir is not None:
                target_dir = (profile_dir / target_dir).resolve()
            else:
                target_dir = target_dir.resolve()
            if not _load_dir_payload(target_dir):
                raise FileNotFoundError(f"Plugin path has neither mactrl-plugin.yaml nor pyproject.toml: {target_dir}")
        elif spec.source.startswith("github:"):
            owner, repo, ref, subdir = _parse_github_source_parts(spec.source)
            root = cache_root if cache_root is not None else plugin_cache_dir("plugins")
            checkout = _github_checkout_dir(root, owner, repo)
            loaded_from_disk = False
            if subdir:
                # Prefer MACTRL_SOURCE_DIR / profile.source_dir monorepo checkout when present.
                if source_dir is not None:
                    local_candidate = (source_dir / subdir).resolve()
                    if _load_dir_payload(local_candidate, fallback_repo_name=Path(subdir).name):
                        loaded_from_disk = True
                if not loaded_from_disk:
                    cached_candidate = (checkout / subdir).resolve()
                    if _load_dir_payload(cached_candidate, fallback_repo_name=Path(subdir).name):
                        plugin_cache_checkout = str(checkout)
                        loaded_from_disk = True
            else:
                if _load_dir_payload(checkout, fallback_repo_name=repo):
                    plugin_cache_checkout = str(checkout)
                    loaded_from_disk = True
            if not loaded_from_disk:
                # Fresh Mac before `mactrl sync` runs `plugins-fetch`: never crash read-only commands!
                status = "uncached"
                git_url = f"git+https://github.com/{owner}/{repo}.git@{ref}"
                if subdir:
                    git_url = f"{git_url}#subdirectory={subdir}"
                pkg_label = spec.name or (Path(subdir).name if subdir else repo)
                if not spec.requires.python:
                    extra_python_reqs.append(f"{pkg_label} @ {git_url}")
                if effective_python_source is None:
                    effective_python_source = git_url
        elif spec.source.startswith("pypi:"):
            req_spec = spec.source[5:].strip()
            req_obj = Requirement(req_spec)
            dist_name = canonicalize_name(req_obj.name)
            discovered = _discover_installed_pypi_manifest(
                dist_name, mactrl_version=mactrl_version, core_version=core_version
            )
            if discovered is not None:
                manifest_data = discovered
            else:
                status = "uncached"
            extra_python_reqs.append(req_spec)
    elif spec.manifest is not None:
        manifest_path = Path(spec.manifest).expanduser()
        if not manifest_path.is_absolute() and profile_dir is not None:
            manifest_path = (profile_dir / manifest_path).resolve()
        manifest_data = load_plugin_manifest_file(
            manifest_path, mactrl_version=mactrl_version, core_version=core_version
        )
        source_label = str(manifest_path)
        plugin_dir = str(manifest_path.parent)
    elif spec.name is not None and source_dir is not None:
        # Concise monorepo declaration (`- name: <plugin>`): resolve from `{source_dir}/packages/...`.
        resolved_pkg = _resolve_monorepo_plugin_dir(source_dir, spec.name)
        if resolved_pkg is not None:
            _load_dir_payload(resolved_pkg, fallback_repo_name=spec.name)
            source_label = f"monorepo:{resolved_pkg.relative_to(source_dir).as_posix()}"

    plugin_name = spec.name or str(manifest_data.get("name") or "") or _derive_fallback_plugin_name(spec)
    _validate_identifier(plugin_name, "Plugin name")

    manifest_req = PluginRequiresSpec.model_validate(manifest_data.get("requires") or {})
    inline_extra_req = PluginRequiresSpec(python=extra_python_reqs) if extra_python_reqs else PluginRequiresSpec()
    combined_req, _ = merge_plugin_requires(
        [(plugin_name, manifest_req), (plugin_name, inline_extra_req), (plugin_name, spec.requires)]
    )
    if effective_python_source is not None and combined_req.python:
        candidates = [
            str(manifest_data.get("distribution") or ""),
            plugin_name,
            str(manifest_data.get("name") or ""),
            str(manifest_data.get("package") or ""),
        ]
        rewritten = _rewrite_python_source(
            combined_req.python,
            python_source=effective_python_source,
            candidate_names=candidates,
        )
        combined_req = combined_req.model_copy(update={"python": rewritten})

    # Auto-wire transitive internal monorepo Python dependencies (P-04, P-05).
    if plugin_dir is not None:
        plugin_dir_path = Path(plugin_dir)
        mono_root = _find_monorepo_root(plugin_dir_path)
        if mono_root is not None:
            wired = _resolve_monorepo_transitive_python_reqs(
                plugin_dir_path, combined_req.python, repo_root=mono_root
            )
            combined_req = combined_req.model_copy(update={"python": wired})

    effective_vars = _expand_var_map(manifest_data.get("vars"), spec.vars)

    manifest_phases: list[ExternalPhaseSpec] = []
    for entry in manifest_data.get("phases") or ():
        parsed_phase = _phase_from_manifest_entry(entry)
        if parsed_phase is not None:
            manifest_phases.append(_apply_plugin_vars_to_phase(parsed_phase, variables=effective_vars, extra_env=spec.env))
    inline_phases = [
        _apply_plugin_vars_to_phase(phase, variables=effective_vars, extra_env=spec.env)
        for phase in spec.phases
    ]
    phases_by_name: dict[str, ExternalPhaseSpec] = {}
    for phase in (*manifest_phases, *inline_phases):
        phases_by_name[phase.name] = phase

    commands_by_name: dict[str, ExternalCommandSpec] = {}
    raw_commands = manifest_data.get("commands")
    if isinstance(raw_commands, Mapping):
        for cmd_name, raw_cmd in raw_commands.items():
            parsed_cmd = _command_from_manifest_entry(raw_cmd)
            if parsed_cmd is not None:
                _validate_identifier(str(cmd_name), "Plugin command name")
                commands_by_name[str(cmd_name)] = _apply_plugin_vars_to_command(
                    parsed_cmd, variables=effective_vars, extra_env=spec.env
                )
    for cmd_name, cmd_spec in spec.commands.items():
        commands_by_name[cmd_name] = _apply_plugin_vars_to_command(
            cmd_spec, variables=effective_vars, extra_env=spec.env
        )

    inventory_by_name: dict[str, ExternalInventorySpec] = {}
    for entry in manifest_data.get("inventory") or ():
        parsed_inv = _inventory_from_manifest_entry(entry)
        if parsed_inv is not None:
            inventory_by_name[parsed_inv.name] = _apply_plugin_vars_to_inventory(parsed_inv, variables=effective_vars)
    for inv_spec in spec.inventory:
        inventory_by_name[inv_spec.name] = _apply_plugin_vars_to_inventory(inv_spec, variables=effective_vars)

    services_out: list[PluginServiceSpec] = []
    for raw_svc in manifest_data.get("services") or ():
        parsed_svc = _service_from_manifest_entry(
            raw_svc, owner=plugin_name, default_module=spec.module, variables=effective_vars
        )
        if parsed_svc is not None:
            services_out.append(parsed_svc)

    mcp_out: dict[str, dict[str, Any]] = {}
    raw_mcp = manifest_data.get("mcp_servers")
    if isinstance(raw_mcp, Mapping):
        for srv_name, srv_spec in raw_mcp.items():
            if isinstance(srv_spec, Mapping):
                mcp_out[str(srv_name)] = dict(srv_spec)

    raw_fragment = manifest_data.get("claude_settings_fragment") or manifest_data.get("claude_fragment")
    fragment_out = dict(raw_fragment) if isinstance(raw_fragment, Mapping) and raw_fragment else {}

    uninstall_steps = _parse_uninstall_entries(manifest_data.get("uninstall"), variables=effective_vars)
    required_plugins = tuple(manifest_req.plugins)
    plain_vars = {k: v for k, v in effective_vars.items() if not k.startswith("vars.")}

    fallback_slug = _derive_fallback_plugin_name(spec)
    return LoadedPlugin(
        name=plugin_name,
        slug=fallback_slug,
        active=active,
        status=status,
        source=source_label,
        module=spec.module,
        plugin_dir=plugin_dir,
        cache_dir=plugin_cache_checkout,
        requires=combined_req,
        phases=tuple(phases_by_name.values()),
        commands=commands_by_name,
        inventory=tuple(inventory_by_name.values()),
        services=tuple(services_out),
        mcp_servers=mcp_out,
        claude_settings_fragment=fragment_out,
        uninstall=uninstall_steps,
        required_plugins=required_plugins,
        vars=plain_vars,
    )


def resolve_profile_plugins(
    profile: Any,
    *,
    mactrl_version: str | None = None,
    core_version: str | None = None,
) -> ResolvedPlugins:
    """Resolve all `profile.plugins` (source/manifest/inline/monorepo) merged with direct `external_*` entries.

    Inactive plugins (`enabled: false` or gated by a disabled module) remain visible in
    `ResolvedPlugins.plugins` with `active=False` without touching disk, and uncached remote
    plugins report `status='uncached'` instead of crashing read-only commands.
    """
    raw_plugins: Sequence[PluginLoadSpec] = tuple(getattr(profile, "plugins", ()) or ())
    enabled_modules = set(getattr(profile, "enabled_modules", ()) or ())
    profile_str = _profile_path_str(profile)
    profile_dir = Path(profile_str).parent if profile_str else None
    cache_root = plugin_cache_root(profile)
    source_dir = resolve_source_dir(profile)

    loaded: list[LoadedPlugin] = []
    seen_plugin_names: set[str] = set()
    for spec in raw_plugins:
        plugin = _load_one_plugin(
            spec,
            enabled_modules=enabled_modules,
            profile_dir=profile_dir,
            cache_root=cache_root,
            source_dir=source_dir,
            mactrl_version=mactrl_version,
            core_version=core_version,
        )
        if plugin.name in seen_plugin_names:
            raise ValueError(f"Duplicate plugin name: {plugin.name!r}.")
        seen_plugin_names.add(plugin.name)
        loaded.append(plugin)

    active_plugins = [p for p in loaded if p.active]
    active_names = {p.name for p in active_plugins}
    active_slugs = {p.slug for p in active_plugins if p.slug}
    active_identities = active_names | active_slugs
    plugin_dirs = {p.name: p.plugin_dir for p in active_plugins if p.plugin_dir}
    merged_requires, sources_by_item = merge_plugin_requires([(p.name, p.requires) for p in active_plugins])

    missing_plugin_deps: dict[str, tuple[str, ...]] = {}
    for plugin in active_plugins:
        missing = tuple(dep for dep in plugin.required_plugins if dep not in active_identities)
        if missing:
            missing_plugin_deps[plugin.name] = missing

    phases_out: list[ExternalPhaseSpec] = []
    phase_map: dict[str, ExternalPhaseSpec] = {}
    phase_sources: dict[str, str] = {}
    for plugin in active_plugins:
        for phase in plugin.phases:
            if phase.name in phase_map:
                if phase_map[phase.name] != phase:
                    raise ValueError(
                        f"Conflicting phase {phase.name!r} declared by plugins "
                        f"{phase_sources[phase.name]!r} and {f'plugin:{plugin.name}'!r}."
                    )
                continue
            phase_map[phase.name] = phase
            phase_sources[phase.name] = f"plugin:{plugin.name}"
            phases_out.append(phase)

    for phase in getattr(profile, "external_phases", ()) or ():
        if phase.name in phase_map:
            # Explicit profile external_phases entry overrides a plugin phase of the same name.
            phases_out = [phase if item.name == phase.name else item for item in phases_out]
            phase_map[phase.name] = phase
            phase_sources[phase.name] = "external"
            continue
        phase_map[phase.name] = phase
        phase_sources[phase.name] = "external"
        phases_out.append(phase)

    commands_out: dict[str, ExternalCommandSpec] = {}
    cmd_owners: dict[str, str] = {}
    for plugin in active_plugins:
        for cmd_name, cmd_spec in plugin.commands.items():
            if cmd_name in commands_out and commands_out[cmd_name] != cmd_spec:
                raise ValueError(
                    f"Conflicting command {cmd_name!r} declared by plugins "
                    f"{cmd_owners[cmd_name]!r} and {plugin.name!r}."
                )
            commands_out[cmd_name] = cmd_spec
            cmd_owners[cmd_name] = plugin.name
    for cmd_name, cmd_spec in (getattr(profile, "external_commands", {}) or {}).items():
        commands_out[cmd_name] = cmd_spec

    inv_out: list[ExternalInventorySpec] = []
    inv_map: dict[str, ExternalInventorySpec] = {}
    inv_owners: dict[str, str] = {}
    for plugin in active_plugins:
        for inv_spec in plugin.inventory:
            if inv_spec.name in inv_map:
                if inv_map[inv_spec.name] != inv_spec:
                    raise ValueError(
                        f"Conflicting inventory provider {inv_spec.name!r} declared by plugins "
                        f"{inv_owners[inv_spec.name]!r} and {plugin.name!r}."
                    )
                continue
            inv_map[inv_spec.name] = inv_spec
            inv_owners[inv_spec.name] = plugin.name
            inv_out.append(inv_spec)
    for inv_spec in getattr(profile, "external_inventory", ()) or ():
        if inv_spec.name in inv_map:
            inv_out = [inv_spec if item.name == inv_spec.name else item for item in inv_out]
            inv_map[inv_spec.name] = inv_spec
            continue
        inv_map[inv_spec.name] = inv_spec
        inv_out.append(inv_spec)

    services_out: list[PluginServiceSpec] = []
    service_owners: dict[str, str] = {}
    for plugin in active_plugins:
        for svc_entry in plugin.services:
            label = svc_entry.spec.label
            if label in service_owners:
                raise ValueError(
                    f"Conflicting service {label!r} declared by plugins "
                    f"{service_owners[label]!r} and {plugin.name!r}."
                )
            service_owners[label] = plugin.name
            services_out.append(svc_entry)

    mcp_out: dict[str, dict[str, Any]] = {}
    mcp_owners: dict[str, str] = {}
    for plugin in active_plugins:
        for srv_name, srv_spec in plugin.mcp_servers.items():
            if srv_name in mcp_out and mcp_out[srv_name] != srv_spec:
                raise ValueError(
                    f"Conflicting MCP server {srv_name!r} declared by plugins "
                    f"{mcp_owners[srv_name]!r} and {plugin.name!r}."
                )
            mcp_out[srv_name] = dict(srv_spec)
            mcp_owners[srv_name] = plugin.name

    fragments_out: dict[str, dict[str, Any]] = {}
    uninstall_out: dict[str, tuple[tuple[str, ...], ...]] = {}
    for plugin in active_plugins:
        if plugin.claude_settings_fragment:
            fragments_out[plugin.name] = dict(plugin.claude_settings_fragment)
        if plugin.uninstall:
            uninstall_out[plugin.name] = plugin.uninstall

    return ResolvedPlugins(
        plugins=tuple(loaded),
        requires=merged_requires,
        phases=tuple(phases_out),
        commands=commands_out,
        inventory=tuple(inv_out),
        services=tuple(services_out),
        mcp_servers=mcp_out,
        mcp_owners=mcp_owners,
        claude_settings_fragments=fragments_out,
        uninstall_by_plugin=uninstall_out,
        missing_plugin_deps=missing_plugin_deps,
        phase_sources=phase_sources,
        sources_by_item=sources_by_item,
        plugin_dirs=plugin_dirs,
    )


def _ownership_ledger_path(profile: Any) -> Path | None:
    raw = getattr(profile, "state_dir", None)
    if not raw:
        return None
    return core_state_dir(explicit=str(raw)) / OWNERSHIP_FILE


def load_ownership_ledger(state_dir: Path) -> dict[str, Any]:
    """Load `{state_dir}/ownership.json` mapping plugins to their owned services, MCP servers, cache dirs, and uninstall steps."""
    path = Path(state_dir).expanduser() / OWNERSHIP_FILE
    if not path.is_file():
        return {"schema_version": 2, "plugins": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema_version": 2, "plugins": {}}
    if not isinstance(data, dict) or not isinstance(data.get("plugins"), dict):
        return {"schema_version": 2, "plugins": {}}
    return data


def save_ownership_ledger(state_dir: Path, ledger: Mapping[str, Any]) -> Path:
    """Atomically persist `{state_dir}/ownership.json`."""
    path = Path(state_dir).expanduser() / OWNERSHIP_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 2,
        "plugins": dict(ledger.get("plugins") or {}),
    }
    write_file_locked(
        path,
        (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        mode="atomic",
        file_mode=0o644,
    )
    return path


def record_plugin_ownership(profile: Any, resolved: ResolvedPlugins) -> dict[str, Any]:
    """Record active plugin ownership into `{state_dir}/ownership.json` (services, MCP, npm, uninstall, cache dirs).

    Retains previously recorded ownership entries for disabled/removed plugins only until their
    pending `npm` / `python` packages have been pruned by `mactrl sync` (D-19).
    """
    ledger_path = _ownership_ledger_path(profile)
    if ledger_path is None:
        return {"schema_version": 2, "plugins": {}}
    state_root = ledger_path.parent
    existing = load_ownership_ledger(state_root)
    plugins_map = dict(existing.get("plugins") or {})
    active_names: set[str] = set()
    for plugin in resolved.plugins:
        if not plugin.active:
            continue
        active_names.add(plugin.name)
        plugins_map[plugin.name] = {
            "slug": plugin.slug or plugin.name,
            "source": plugin.source,
            "services": sorted(svc.spec.label for svc in plugin.services),
            "mcp_servers": sorted(plugin.mcp_servers),
            "npm": list(plugin.requires.npm),
            "python": list(plugin.requires.python),
            "uninstall": [list(step) for step in plugin.uninstall],
            "cache_dir": plugin.cache_dir,
            "claude_settings_owner": str(plugin.claude_settings_fragment.get("owner") or "") or None,
        }
    for key in list(plugins_map):
        if key in active_names:
            continue
        entry = plugins_map[key]
        if not isinstance(entry, Mapping):
            del plugins_map[key]
            continue
        if entry.get("npm") or entry.get("python"):
            updated_entry = dict(entry)
            updated_entry["pending_prune"] = True
            plugins_map[key] = updated_entry
        elif entry.get("pending_prune") or (not entry.get("uninstall") and not entry.get("cache_dir")):
            del plugins_map[key]
    updated = {"schema_version": 2, "plugins": plugins_map}
    save_ownership_ledger(state_root, updated)
    return updated


def clear_pending_pruned_ownership(
    state_dir: Path,
    manager: str,
    *,
    active_plugins: Iterable[str] | None = None,
) -> None:
    """Clear `manager` ('npm' or 'python') from inactive/removed plugin entries after sync has pruned them."""
    ledger = load_ownership_ledger(state_dir)
    plugins_map = dict(ledger.get("plugins") or {})
    active_set = set(active_plugins) if active_plugins is not None else None
    changed = False
    for key in list(plugins_map):
        if active_set is not None and key in active_set:
            continue
        entry = plugins_map[key]
        if not isinstance(entry, Mapping):
            continue
        if active_set is None and not entry.get("pending_prune"):
            continue
        updated_entry = dict(entry)
        if updated_entry.get(manager):
            updated_entry[manager] = []
            changed = True
        has_pkg_left = bool(updated_entry.get("npm") or updated_entry.get("python"))
        has_unrun_cleanup = bool(not updated_entry.get("pending_prune") and (updated_entry.get("uninstall") or updated_entry.get("cache_dir")))
        if not has_pkg_left and not has_unrun_cleanup:
            del plugins_map[key]
            changed = True
        elif changed:
            if has_pkg_left and not updated_entry.get("pending_prune"):
                updated_entry["pending_prune"] = True
            plugins_map[key] = updated_entry
    if changed:
        save_ownership_ledger(state_dir, {"schema_version": 2, "plugins": plugins_map})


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
        entry = plugins_map[ledger_key]
        remaining_npm = list(entry.get("npm") or ()) if isinstance(entry, Mapping) else []
        remaining_python = list(entry.get("python") or ()) if isinstance(entry, Mapping) else []
        if remaining_npm or remaining_python:
            # Keep pending npm/python ownership in the ledger until the next `mactrl sync` prunes them (D-19).
            plugins_map[ledger_key] = {
                "slug": str(entry.get("slug") or ledger_key) if isinstance(entry, Mapping) else ledger_key,
                "npm": remaining_npm,
                "python": remaining_python,
                "pending_prune": True,
            }
        else:
            del plugins_map[ledger_key]
        save_ownership_ledger(state_root, {"schema_version": 2, "plugins": plugins_map})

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
    staging_parent = Path(tempfile.mkdtemp(prefix=f".staging-{checkout.name}-", dir=cache_root))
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


def run_fetch_plugins_phase(
    profile: Any,
    *,
    dry_run: bool,
    runner: Runner | None = None,
    only: Sequence[str] = (),
) -> PhaseResult:
    """Clone or update cached `github:` plugins under `<cache_dir>/plugins/` before brew/python sync.

    Deduplicates shared monorepo checkouts (`#subdir`), degrades gracefully to a `stale/offline`
    warning when offline and a usable cached checkout matches the requested ref, and prunes
    unreferenced `<owner>__<repo>` cache directories when no active plugin uses them (D-19).
    """
    raw_plugins: Sequence[PluginLoadSpec] = tuple(getattr(profile, "plugins", ()) or ())
    enabled_modules = set(getattr(profile, "enabled_modules", ()) or ())
    cache_root = plugin_cache_root(profile)
    run = system_runner if runner is None else runner
    only_set = set(only)
    actions: list[str] = []
    warnings: list[str] = []
    failures: list[str] = []
    stale_offline: list[str] = []
    updated_any = False

    active_checkout_names: set[str] = set()
    remote_specs: list[tuple[str, str, str, str]] = []
    seen_repos: set[tuple[str, str, str]] = set()
    for spec in raw_plugins:
        if not (spec.enabled and (spec.module is None or spec.module in enabled_modules)):
            continue
        if not spec.source or not spec.source.startswith("github:"):
            continue
        owner, repo, ref, subdir = _parse_github_source_parts(spec.source)
        active_checkout_names.add(f"{owner}__{repo}")
        name = spec.name or (Path(subdir).name if subdir else repo)
        if only_set and name not in only_set and repo not in only_set:
            continue
        repo_key = (owner, repo, ref)
        if repo_key in seen_repos:
            continue
        seen_repos.add(repo_key)
        remote_specs.append((name if not subdir else repo, owner, repo, ref))

    # Prune unreferenced `<owner>__<repo>` checkouts when running full fetch (D-19).
    if not only_set and cache_root.is_dir():
        for entry in sorted(cache_root.iterdir()):
            if not entry.is_dir() or entry.name.startswith(".") or "__" not in entry.name:
                continue
            if entry.name not in active_checkout_names:
                actions.append(f"prune unreferenced plugin cache {entry}")
                if not dry_run:
                    shutil.rmtree(entry, ignore_errors=True)
                    updated_any = True

    if not remote_specs and not actions:
        return PhaseResult(name="plugins-fetch", status="ok", message="No remote GitHub plugins to fetch.")

    if not dry_run and remote_specs:
        cache_root.mkdir(parents=True, exist_ok=True)
    for name, owner, repo, ref in remote_specs:
        checkout = _github_checkout_dir(cache_root, owner, repo)
        url = f"https://github.com/{owner}/{repo}.git"
        if (checkout / ".git").exists():
            if dry_run:
                actions.append(f"update {name} ({owner}/{repo}@{ref}) in {checkout}")
                continue
            fetched = run(["git", "-C", str(checkout), "fetch", "--depth", "1", "origin", ref], capture=True, timeout=300)
            if not succeeded(fetched):
                if _checkout_matches_ref(checkout, ref, runner=run):
                    stale_offline.append(name)
                    warnings.append(
                        f"{name}: stale/offline — using cached checkout at {ref} ({describe_failure(fetched)})"
                    )
                    actions.append(f"kept stale/offline cache for {name} ({owner}/{repo}@{ref}) in {checkout}")
                else:
                    failures.append(f"{name}: {describe_failure(fetched)}")
                continue
            checked = run(["git", "-C", str(checkout), "checkout", "--force", "FETCH_HEAD"], capture=True, timeout=120)
            if not succeeded(checked):
                failures.append(f"{name}: {describe_failure(checked)}")
                continue
            _write_checkout_ref(checkout, ref)
            actions.append(f"update {name} ({owner}/{repo}@{ref}) in {checkout}")
            updated_any = True
        else:
            if dry_run:
                actions.append(f"clone {name} ({owner}/{repo}@{ref}) into {checkout}")
                continue
            err = _clone_plugin_atomically(checkout, url=url, ref=ref, cache_root=cache_root, runner=run)
            if err is not None:
                failures.append(f"{name}: {err}")
                continue
            actions.append(f"clone {name} ({owner}/{repo}@{ref}) into {checkout}")
            updated_any = True

    details: dict[str, Any] = {"stale_offline": list(stale_offline)} if stale_offline else {}
    if failures:
        return PhaseResult(
            name="plugins-fetch",
            status="failed",
            message="; ".join(failures),
            actions=tuple(actions),
            warnings=tuple(warnings),
            details=details,
            exit_code=1,
        )
    if stale_offline:
        msg = f"stale/offline: using cached checkout(s) for {', '.join(stale_offline)}"
        return PhaseResult(
            name="plugins-fetch",
            status="changed" if updated_any else "ok",
            message=msg,
            actions=tuple(actions),
            warnings=tuple(warnings),
            details=details,
        )
    return PhaseResult(
        name="plugins-fetch",
        status="changed" if (updated_any or (dry_run and actions)) else "ok",
        actions=tuple(actions),
        warnings=tuple(warnings),
        details=details,
    )


def _profile_codec(path: Path) -> Literal["yaml", "json", "toml"]:
    suffix = path.suffix.lower()
    if suffix in (".yaml", ".yml"):
        return "yaml"
    if suffix == ".json":
        return "json"
    if suffix == ".toml":
        return "toml"
    raise ValueError(f"Unsupported profile extension {path.suffix!r}.")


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
    manifest = str(entry.get("manifest") or "")
    if manifest:
        p = Path(manifest).expanduser()
        return p.parent.name if p.name.startswith("mactrl-plugin.") else p.stem
    return ""


def add_plugin_to_profile(
    profile_path: Path,
    source: str,
    *,
    name: str | None = None,
    module: str | None = None,
) -> dict[str, Any]:
    """Validate and add a single-source or concise monorepo-name plugin entry to the profile file."""
    cleaned = source.strip()
    is_concise_name = (
        not cleaned.startswith(("path:", "github:", "pypi:"))
        and _NAME_RE.fullmatch(cleaned) is not None
    )
    if is_concise_name:
        spec = PluginLoadSpec(name=name or cleaned, module=module)
    else:
        spec = PluginLoadSpec(source=cleaned, name=name, module=module)
    store = ResourceStore(ResourceSpec(path=profile_path, codec=_profile_codec(profile_path)))
    rev = store.read()
    doc = dict(rev.value)
    plugins = list(doc.get("plugins") or [])
    target_name = _derive_fallback_plugin_name(spec)
    if any(_entry_name(item) == target_name for item in plugins if isinstance(item, Mapping)):
        raise ValueError(f"Plugin {target_name!r} is already declared in {profile_path}.")
    entry: dict[str, Any] = {}
    if spec.source is not None:
        entry["source"] = spec.source
        if name is not None:
            entry["name"] = name
    else:
        entry["name"] = target_name
    if module is not None:
        entry["module"] = module
    plugins.append(entry)
    doc["plugins"] = plugins
    store.save(doc, expected_rev=rev.rev)
    return {"action": "added", "name": target_name, "source": spec.source or f"monorepo:{target_name}", "module": module}


def _cache_root_from_doc(doc: Mapping[str, Any]) -> Path:
    raw_cache = str(doc.get("cache_dir") or "").strip()
    return core_cache_dir(explicit=raw_cache or None) / "plugins"


def _manifest_name_from_dir(target_dir: Path) -> str | None:
    manifest_path = target_dir / "mactrl-plugin.yaml"
    if manifest_path.is_file():
        try:
            data = load_plugin_manifest_file(manifest_path)
            name = str(data.get("name") or "").strip()
            if name:
                return name
        except (OSError, ValueError):
            return None
    pyproject = target_dir / "pyproject.toml"
    if pyproject.is_file():
        meta = _read_pyproject(target_dir)
        if meta:
            proj_name = str((meta.get("project") or {}).get("name") or "").strip()
            if proj_name:
                return proj_name
    return None


def _entry_manifest_name(
    entry: Mapping[str, Any],
    *,
    profile_dir: Path,
    cache_root: Path,
) -> str | None:
    src = str(entry.get("source") or "").strip()
    if src.startswith("path:"):
        raw_dir = src[5:].strip()
        if not raw_dir:
            return None
        target_dir = Path(raw_dir).expanduser()
        if not target_dir.is_absolute():
            target_dir = (profile_dir / target_dir).resolve()
        return _manifest_name_from_dir(target_dir)
    if src.startswith("github:"):
        try:
            owner, repo, _, subdir = _parse_github_source_parts(src)
        except ValueError:
            return None
        if subdir:
            src_dir = resolve_source_dir()
            if src_dir is not None:
                found = _manifest_name_from_dir(src_dir / subdir)
                if found:
                    return found
        checkout = _github_checkout_dir(cache_root, owner, repo)
        return _manifest_name_from_dir(checkout / subdir if subdir else checkout)
    if src.startswith("pypi:"):
        try:
            dist_name = canonicalize_name(Requirement(src[5:].strip()).name)
        except InvalidRequirement:
            return None
        discovered = _discover_installed_pypi_manifest(dist_name)
        if discovered:
            name = str(discovered.get("name") or "").strip()
            return name or None
        return None
    manifest = str(entry.get("manifest") or "").strip()
    if manifest:
        manifest_path = Path(manifest).expanduser()
        if not manifest_path.is_absolute():
            manifest_path = (profile_dir / manifest_path).resolve()
        if manifest_path.is_file():
            try:
                data = load_plugin_manifest_file(manifest_path)
                name = str(data.get("name") or "").strip()
                return name or None
            except (OSError, ValueError):
                return None
    explicit_name = str(entry.get("name") or "").strip()
    if explicit_name:
        src_dir = resolve_source_dir()
        if src_dir is not None:
            pkg_dir = _resolve_monorepo_plugin_dir(src_dir, explicit_name)
            if pkg_dir is not None:
                return _manifest_name_from_dir(pkg_dir)
    return None


def _entry_aliases(
    entry: Mapping[str, Any],
    *,
    profile_dir: Path,
    cache_root: Path,
) -> tuple[str, set[str]]:
    slug = _entry_name(entry)
    aliases: set[str] = set()
    if slug:
        aliases.add(slug)
    explicit = str(entry.get("name") or "").strip()
    if explicit:
        aliases.add(explicit)
    manifest_name = _entry_manifest_name(entry, profile_dir=profile_dir, cache_root=cache_root)
    if manifest_name:
        aliases.add(manifest_name)
    label = explicit or manifest_name or slug
    if slug and label != slug:
        display = f"{label} ({slug})"
    else:
        display = label or "<unnamed>"
    return display, aliases


def _match_plugin_index(
    plugins: Sequence[Any],
    query: str,
    *,
    profile_path: Path,
    cache_root: Path,
) -> tuple[int, str]:
    profile_dir = profile_path.expanduser().absolute().parent
    matches: list[tuple[int, str]] = []
    for idx, item in enumerate(plugins):
        if not isinstance(item, Mapping):
            continue
        display, aliases = _entry_aliases(item, profile_dir=profile_dir, cache_root=cache_root)
        if query in aliases:
            matches.append((idx, display))
    if not matches:
        raise ValueError(f"Plugin {query!r} not found in {profile_path}.")
    if len(matches) > 1:
        details = ", ".join(display for _, display in matches)
        raise ValueError(
            f"Ambiguous plugin name {query!r} matches multiple entries in {profile_path}: {details}; "
            "specify a unique plugin name or repo slug."
        )
    idx, _ = matches[0]
    return idx, _entry_name(plugins[idx]) or query


def remove_plugin_from_profile(profile_path: Path, name: str) -> dict[str, Any]:
    """Remove a plugin entry matching manifest `name` or profile slug from the profile file."""
    store = ResourceStore(ResourceSpec(path=profile_path, codec=_profile_codec(profile_path)))
    rev = store.read()
    doc = dict(rev.value)
    plugins = list(doc.get("plugins") or [])
    idx, matched_slug = _match_plugin_index(
        plugins,
        name,
        profile_path=profile_path,
        cache_root=_cache_root_from_doc(doc),
    )
    kept = [item for i, item in enumerate(plugins) if i != idx]
    doc["plugins"] = kept
    store.save(doc, expected_rev=rev.rev)
    return {"action": "removed", "name": name, "slug": matched_slug}


def set_plugin_enabled_in_profile(profile_path: Path, name: str, *, enabled: bool) -> dict[str, Any]:
    """Toggle `enabled` on a plugin entry matching manifest `name` or profile slug in the profile file."""
    store = ResourceStore(ResourceSpec(path=profile_path, codec=_profile_codec(profile_path)))
    rev = store.read()
    doc = dict(rev.value)
    plugins = [dict(item) if isinstance(item, Mapping) else item for item in (doc.get("plugins") or [])]
    idx, matched_slug = _match_plugin_index(
        plugins,
        name,
        profile_path=profile_path,
        cache_root=_cache_root_from_doc(doc),
    )
    plugins[idx]["enabled"] = enabled
    doc["plugins"] = plugins
    store.save(doc, expected_rev=rev.rev)
    return {"action": "enabled" if enabled else "disabled", "name": name, "slug": matched_slug, "enabled": enabled}


def _resolved_plugins_for(profile: Any) -> ResolvedPlugins | None:
    try:
        return resolve_profile_plugins(profile)
    except (OSError, ValueError):
        return None


def _resolved_dirs_for(profile: Any) -> dict[str, str]:
    resolved = _resolved_plugins_for(profile)
    return resolved.plugin_dirs if resolved is not None else {}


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


def run_external_phase(
    spec: ExternalPhaseSpec,
    profile: Any,
    *,
    dry_run: bool = False,
    runner: Runner | None = None,
) -> PhaseResult:
    """Execute one profile-declared external phase and normalize its output into a PhaseResult."""
    resolved = _resolved_plugins_for(profile)
    plugin_dirs = resolved.plugin_dirs if resolved is not None else {}
    extra_vars = {f"plugin_dir:{pname}": pdir for pname, pdir in plugin_dirs.items()}
    argv = expand_argv(spec.argv, profile, extra_vars=extra_vars)
    installed, probe_bin = _check_binary(spec.when_installed, argv, profile)
    managed_bin_dir: Path | None = None
    if dry_run:
        retired_roots = _retired_roots_for(profile)
        if retired_roots:
            retired_hit = _retired_binary_path(argv[0], retired_roots)
            if retired_hit is not None:
                replacement, managed_bin_dir = _managed_uv_binary(argv[0])
                if replacement is not None:
                    argv = [replacement, *argv[1:]]
                    installed = True
                else:
                    return PhaseResult(
                        name=spec.name,
                        status="skipped",
                        message=(
                            f"{argv[0]} points to a retired legacy path ({retired_hit}); "
                            "awaiting python phase takeover."
                        ),
                        actions=(f"relink {Path(argv[0]).name} during python phase before running {spec.name}",),
                        exit_code=0,
                    )
    if not installed:
        return PhaseResult(
            name=spec.name,
            status="skipped" if spec.optional else "not_installed",
            message=f"{probe_bin} is not installed.",
            exit_code=0 if spec.optional else 1,
        )
    full_argv = [*argv]
    if dry_run and spec.dry_run_args:
        full_argv.extend(expand_argv(spec.dry_run_args, profile, extra_vars=extra_vars))
    if spec.json_args:
        full_argv.extend(expand_argv(spec.json_args, profile, extra_vars=extra_vars))
    env = expand_env(spec.env, profile, extra_vars=extra_vars, plugin_dirs=plugin_dirs)
    # D-18 / PF-04: Export merged enabled plugins' MCP servers JSON; use a private temp file during dry_run
    # so `mactrl sync --dry-run` performs zero writes inside state_dir.
    temp_mcp_json_path: Path | None = None
    if resolved is not None and resolved.plugins and (
        any(p.mcp_servers for p in resolved.plugins) or spec.name.endswith("-mcp")
    ):
        if dry_run:
            payload = (json.dumps(dict(resolved.mcp_servers), indent=2, sort_keys=True) + "\n").encode("utf-8")
            with tempfile.NamedTemporaryFile(
                mode="wb",
                prefix="mactrl-declared-mcp-",
                suffix=".json",
                delete=False,
            ) as tmp:
                tmp.write(payload)
                temp_mcp_json_path = Path(tmp.name)
            os.chmod(temp_mcp_json_path, 0o600)
            env["MACTRL_DECLARED_MCP_JSON"] = str(temp_mcp_json_path)
        else:
            mcp_json_path = _write_declared_mcp_json(profile, resolved.mcp_servers)
            if mcp_json_path is not None:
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
            # If the subprocess returned nonzero despite reporting ok without explicit exit_code, honor nonzero.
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
    name: str,
    spec: ExternalCommandSpec,
    profile: Any,
    extra_argv: Sequence[str],
    *,
    runner: Runner | None = None,
) -> int:
    """Execute one profile-declared external command, returning its exit code (3 if binary is absent)."""
    plugin_dirs = _resolved_dirs_for(profile)
    extra_vars = {f"plugin_dir:{pname}": pdir for pname, pdir in plugin_dirs.items()}
    argv = expand_argv(spec.argv, profile, extra_vars=extra_vars)
    installed, probe_bin = _check_binary(spec.when_installed, argv, profile)
    if not installed:
        import typer

        typer.echo(f"Error: {name}: {probe_bin} is not installed.", err=True)
        return 3
    full_argv = [*argv, *extra_argv]
    env = expand_env(spec.env, profile, extra_vars=extra_vars, plugin_dirs=plugin_dirs)
    run = system_runner if runner is None else runner
    try:
        proc = run(full_argv, env=env, capture=False)
    except OSError as exc:
        import typer

        typer.echo(f"Error: {name}: {exc}", err=True)
        return 1
    if proc.timed_out:
        return 124
    if proc.returncode is None:
        return 1
    return 128 - proc.returncode if proc.returncode < 0 else proc.returncode


def run_external_inventory(
    spec: ExternalInventorySpec,
    profile: Any,
    *,
    runner: Runner | None = None,
) -> dict[str, Any] | None:
    """Invoke one profile-declared external inventory provider and parse its JSON dict, or None if absent."""
    plugin_dirs = _resolved_dirs_for(profile)
    extra_vars = {f"plugin_dir:{pname}": pdir for pname, pdir in plugin_dirs.items()}
    argv = expand_argv(spec.argv, profile, extra_vars=extra_vars)
    installed, _ = _check_binary(spec.when_installed, argv, profile)
    if not installed:
        return None
    env = expand_env({}, profile, extra_vars=extra_vars, plugin_dirs=plugin_dirs)
    run = system_runner if runner is None else runner
    proc = run(argv, env=env, capture=True, timeout=120.0)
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


def merge_phase_order(
    builtin: Sequence[PhaseSpec],
    external: Sequence[ExternalPhaseSpec],
) -> list[PhaseSpec | ExternalPhaseSpec]:
    """Merge built-in and external phases honoring `before` / `after` anchors with cycle detection.

    Delegates to `plan_phase_order` (stdlib `graphlib.TopologicalSorter` with soft edges
    for unloaded anchors and deterministic integer tie-breaking).
    """
    return list(plan_phase_order(builtin, external).phases)
