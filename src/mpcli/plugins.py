"""Generic config-driven external plugin protocol and multi-manager composition for `macctl`.

External tools are declared purely in the user's profile (`plugins`, `external_phases`,
`external_commands`, `external_inventory`) or discovered via `<bin> --wrapper-manifest`.
Loading a plugin merges (deduplicated in memory, without mutating base user files) its
dependencies across Homebrew, Python (`uv`), npm, and Cargo alongside its phases, commands,
and inventory providers. Nothing in `mpcli` hardcodes external product names or imports.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import importlib.metadata as importlib_metadata
import json
import os
from pathlib import Path
import platform
import re
import shutil
from typing import Any, Literal

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
import yaml

from mpcore.fs import ensure_local
from mpcore.resource import ResourceSpec, ResourceStore
from mpcli.phases import PhaseKind, PhaseResult, PhaseSpec, coerce_result
from mpcli.runner import Runner, describe_failure, succeeded, system_runner

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_BREW_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+@/-]*")
_NPM_NAME_RE = re.compile(r"(?:@[\w-][\w.-]*/)?[\w][\w.-]*", flags=re.ASCII)
_CARGO_NAME_RE = re.compile(r"[\w][\w-]*", flags=re.ASCII)
_PLACEHOLDER_RE = re.compile(r"\{([a-z0-9_:-]+)\}")
_GITHUB_SOURCE_RE = re.compile(r"^github:([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)(?:@([A-Za-z0-9._/-]+))?$")
_KIND_ALIASES: dict[str, PhaseKind] = {"check": "probe"}
_VALID_KINDS: frozenset[str] = frozenset({"gate", "step", "probe", "cleanup", "client"})
PluginStatus = Literal["active", "inactive", "uncached"]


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


class ExternalPhaseSpec(BaseModel):
    """Profile-declared external sync phase invoked as a subprocess."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    name: str
    kind: PhaseKind = "step"
    title: str = ""
    argv: list[str]
    when_installed: str | None = None
    after: str | None = None
    before: str | None = None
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

    @field_validator("when_installed", "after", "before")
    @classmethod
    def _optional_str(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or "\0" in value):
            raise ValueError("Value must be nonempty and contain no NUL bytes.")
        return value

    @field_validator("env")
    @classmethod
    def _env(cls, value: dict[str, str]) -> dict[str, str]:
        return _validate_env(value)

    @model_validator(mode="after")
    def _anchors(self) -> ExternalPhaseSpec:
        if self.after is not None and self.after == self.name:
            raise ValueError(f"Phase {self.name!r} cannot be ordered after itself.")
        if self.before is not None and self.before == self.name:
            raise ValueError(f"Phase {self.name!r} cannot be ordered before itself.")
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
        return not any(getattr(self, name) for name in type(self).model_fields)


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
            if not _GITHUB_SOURCE_RE.fullmatch(cleaned) or ".." in cleaned:
                raise ValueError("github: plugin source must match 'github:<owner>/<repo>[@<ref>]'.")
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


class LoadedPlugin(BaseModel):
    """One resolved plugin entry (active, inactive, or uncached) with its effective requirements and hooks."""

    model_config = ConfigDict(frozen=True)

    name: str
    active: bool
    status: PluginStatus = "active"
    source: str
    module: str | None = None
    plugin_dir: str | None = None
    requires: PluginRequiresSpec = Field(default_factory=PluginRequiresSpec)
    phases: tuple[ExternalPhaseSpec, ...] = ()
    commands: dict[str, ExternalCommandSpec] = Field(default_factory=dict)
    inventory: tuple[ExternalInventorySpec, ...] = ()


class ResolvedPlugins(BaseModel):
    """Deduplicated in-memory union of all active plugins plus direct profile `external_*` entries."""

    model_config = ConfigDict(frozen=True)

    plugins: tuple[LoadedPlugin, ...] = ()
    requires: PluginRequiresSpec = Field(default_factory=PluginRequiresSpec)
    phases: tuple[ExternalPhaseSpec, ...] = ()
    commands: dict[str, ExternalCommandSpec] = Field(default_factory=dict)
    inventory: tuple[ExternalInventorySpec, ...] = ()
    phase_sources: dict[str, str] = Field(default_factory=dict)
    sources_by_item: dict[str, dict[str, tuple[str, ...]]] = Field(default_factory=dict)
    plugin_dirs: dict[str, str] = Field(default_factory=dict)


def _default_brew_prefix() -> str:
    return (
        os.environ.get("MACTRL_BREW_PREFIX")
        or os.environ.get("MACOS_PLATFORM_BREW_PREFIX")
        or ("/opt/homebrew" if platform.machine() == "arm64" else "/usr/local")
    )


def effective_search_path(base_path: str | None = None) -> str:
    """Build PATH with `~/.local/bin` and Homebrew `bin` prepended so fresh-Mac first sync finds installed tools."""
    home = Path.home()
    brew_bin = str(Path(_default_brew_prefix()) / "bin")
    brew_sbin = str(Path(_default_brew_prefix()) / "sbin")
    existing = os.environ.get("PATH", "") if base_path is None else base_path
    parts: list[str] = []
    for entry in (str(home / ".local" / "bin"), brew_bin, brew_sbin, *existing.split(os.pathsep)):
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


def _placeholders(profile: Any) -> dict[str, str]:
    home = Path.home()
    profile_str = _profile_path_str(profile)
    profile_dir = str(Path(profile_str).parent) if profile_str else ""
    state_raw = getattr(profile, "state_dir", "") or ""
    cache_raw = getattr(profile, "cache_dir", "") or ""
    state_dir = str(Path(state_raw).expanduser()) if state_raw else ""
    cache_dir = str(Path(cache_raw).expanduser()) if cache_raw else ""
    values = {
        "home": str(home),
        "local_bin": str(home / ".local" / "bin"),
        "brew_prefix": _default_brew_prefix(),
        "profile": profile_str,
        "profile_dir": profile_dir,
        "state_dir": state_dir,
        "cache_dir": cache_dir,
    }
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
    """Replace `{home}`, `{local_bin}`, `{brew_prefix}`, `{profile_dir}`, `{profile}`, `{state_dir}`, `{cache_dir}`, `{plugin_dir:<name>}`, and `extra_vars`."""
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
    if "PATH" not in expanded:
        expanded["PATH"] = effective_search_path()
    dirs = plugin_dirs if plugin_dirs is not None else getattr(profile, "_resolved_plugin_dirs", None)
    if isinstance(dirs, Mapping):
        for pname, pdir in dirs.items():
            env_key = "MACTRL_PLUGIN_DIR_" + re.sub(r"[^A-Za-z0-9]+", "_", pname).upper().strip("_")
            if env_key and env_key not in expanded:
                expanded[env_key] = str(pdir)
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


def _validate_manifest_dict(manifest: Any, *, label: str) -> dict[str, Any]:
    if not isinstance(manifest, dict):
        raise ValueError(f"{label} must be a JSON/YAML object.")
    if manifest.get("schema_version") != 1:
        raise ValueError(
            f"Unsupported wrapper manifest schema_version in {label}: "
            f"{manifest.get('schema_version')!r} (expected 1)."
        )
    if not isinstance(manifest.get("name"), str) or not manifest["name"].strip():
        raise ValueError(f"{label} must declare a nonempty string 'name'.")
    for key in ("phases", "commands"):
        if key in manifest and not isinstance(manifest[key], (list, dict)):
            raise ValueError(f"{label} field {key!r} must be a list or mapping.")
    if "requires" in manifest and not isinstance(manifest["requires"], (dict, type(None))):
        raise ValueError(f"{label} field 'requires' must be a mapping or null.")
    if "claude_fragment" in manifest and not isinstance(manifest["claude_fragment"], (dict, type(None))):
        raise ValueError(f"{label} field 'claude_fragment' must be a mapping or null.")
    if "claude_settings_fragment" in manifest and not isinstance(manifest["claude_settings_fragment"], (dict, type(None))):
        raise ValueError(f"{label} field 'claude_settings_fragment' must be a mapping or null.")
    return manifest


def load_plugin_manifest_file(path: Path) -> dict[str, Any]:
    """Load and validate a schema_version=1 plugin manifest from a YAML or JSON file."""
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
    return _validate_manifest_dict(data, label=str(resolved))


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


def _parse_github_source(source: str) -> tuple[str, str, str]:
    match = _GITHUB_SOURCE_RE.fullmatch(source.strip())
    if match is None:
        raise ValueError(f"Invalid github: plugin source {source!r}.")
    owner, repo, ref = match.groups()
    return owner, repo, ref or "main"


def plugin_cache_root(profile: Any) -> Path:
    """Cache directory for remote plugin checkouts (`<cache_dir>/plugins`)."""
    raw_cache = getattr(profile, "cache_dir", "") or ""
    base = Path(raw_cache).expanduser() if raw_cache else Path.home() / "Library" / "Caches" / "mactrl"
    return base / "plugins"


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
            _, repo, _ = _parse_github_source(spec.source)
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


def _discover_installed_pypi_manifest(dist_name: str) -> dict[str, Any] | None:
    try:
        dist = importlib_metadata.distribution(dist_name)
    except importlib_metadata.PackageNotFoundError:
        return None
    for rel in dist.files or ():
        if rel.name in ("mactrl-plugin.yaml", "mactrl-plugin.yml", "mactrl-plugin.json"):
            located = Path(str(dist.locate_file(rel)))
            if located.is_file():
                try:
                    return load_plugin_manifest_file(located)
                except (OSError, ValueError):
                    return None
    return None


def _load_one_plugin(
    spec: PluginLoadSpec,
    *,
    enabled_modules: set[str],
    profile_dir: Path | None,
    cache_root: Path | None = None,
) -> LoadedPlugin:
    active = spec.enabled and (spec.module is None or spec.module in enabled_modules)
    manifest_data: dict[str, Any] = {}
    source_label = spec.source or "inline"
    plugin_dir: str | None = None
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
            active=False,
            status="inactive",
            source=source_label,
            module=spec.module,
        )

    if spec.source is not None:
        if spec.source.startswith("path:"):
            raw_dir = spec.source[5:].strip()
            target_dir = Path(raw_dir).expanduser()
            if not target_dir.is_absolute() and profile_dir is not None:
                target_dir = (profile_dir / target_dir).resolve()
            else:
                target_dir = target_dir.resolve()
            plugin_dir = str(target_dir)
            manifest_path = target_dir / "mactrl-plugin.yaml"
            if manifest_path.is_file():
                manifest_data = load_plugin_manifest_file(manifest_path)
            elif (target_dir / "pyproject.toml").is_file():
                # Package repo without a manifest (e.g. shared core library like mactrl-core).
                import tomllib

                ensure_local(target_dir / "pyproject.toml")
                meta = tomllib.loads((target_dir / "pyproject.toml").read_text(encoding="utf-8"))
                proj_name = str((meta.get("project") or {}).get("name") or target_dir.name)
                manifest_data = {"schema_version": 1, "name": proj_name, "distribution": proj_name}
                if not spec.requires.python:
                    extra_python_reqs.append(f"{proj_name} @ file://{target_dir}")
            else:
                raise FileNotFoundError(f"Plugin path has neither mactrl-plugin.yaml nor pyproject.toml: {target_dir}")
            if effective_python_source is None:
                effective_python_source = f"file://{target_dir}"
        elif spec.source.startswith("github:"):
            owner, repo, ref = _parse_github_source(spec.source)
            root = cache_root if cache_root is not None else Path.home() / "Library" / "Caches" / "mactrl" / "plugins"
            checkout = _github_checkout_dir(root, owner, repo)
            manifest_path = checkout / "mactrl-plugin.yaml"
            if manifest_path.is_file():
                plugin_dir = str(checkout)
                manifest_data = load_plugin_manifest_file(manifest_path)
                if effective_python_source is None:
                    effective_python_source = f"file://{checkout}"
            elif (checkout / "pyproject.toml").is_file():
                import tomllib

                plugin_dir = str(checkout)
                ensure_local(checkout / "pyproject.toml")
                meta = tomllib.loads((checkout / "pyproject.toml").read_text(encoding="utf-8"))
                proj_name = str((meta.get("project") or {}).get("name") or repo)
                manifest_data = {"schema_version": 1, "name": proj_name, "distribution": proj_name}
                if not spec.requires.python:
                    extra_python_reqs.append(f"{proj_name} @ file://{checkout}")
                if effective_python_source is None:
                    effective_python_source = f"file://{checkout}"
            else:
                # Fresh Mac before `mactrl sync` runs `plugins-fetch`: never crash read-only commands!
                status = "uncached"
                git_url = f"git+https://github.com/{owner}/{repo}.git@{ref}"
                if not spec.requires.python:
                    extra_python_reqs.append(f"{repo} @ {git_url}")
                if effective_python_source is None:
                    effective_python_source = git_url
        elif spec.source.startswith("pypi:"):
            req_spec = spec.source[5:].strip()
            req_obj = Requirement(req_spec)
            dist_name = canonicalize_name(req_obj.name)
            discovered = _discover_installed_pypi_manifest(dist_name)
            if discovered is not None:
                manifest_data = discovered
            else:
                status = "uncached"
            extra_python_reqs.append(req_spec)
    elif spec.manifest is not None:
        manifest_path = Path(spec.manifest).expanduser()
        if not manifest_path.is_absolute() and profile_dir is not None:
            manifest_path = (profile_dir / manifest_path).resolve()
        manifest_data = load_plugin_manifest_file(manifest_path)
        source_label = str(manifest_path)
        plugin_dir = str(manifest_path.parent)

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

    manifest_phases: list[ExternalPhaseSpec] = []
    for entry in manifest_data.get("phases") or ():
        parsed_phase = _phase_from_manifest_entry(entry)
        if parsed_phase is not None:
            manifest_phases.append(_apply_plugin_vars_to_phase(parsed_phase, variables=spec.vars, extra_env=spec.env))
    inline_phases = [
        _apply_plugin_vars_to_phase(phase, variables=spec.vars, extra_env=spec.env)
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
                    parsed_cmd, variables=spec.vars, extra_env=spec.env
                )
    for cmd_name, cmd_spec in spec.commands.items():
        commands_by_name[cmd_name] = _apply_plugin_vars_to_command(
            cmd_spec, variables=spec.vars, extra_env=spec.env
        )

    inventory_by_name: dict[str, ExternalInventorySpec] = {}
    for entry in manifest_data.get("inventory") or ():
        parsed_inv = _inventory_from_manifest_entry(entry)
        if parsed_inv is not None:
            inventory_by_name[parsed_inv.name] = _apply_plugin_vars_to_inventory(parsed_inv, variables=spec.vars)
    for inv_spec in spec.inventory:
        inventory_by_name[inv_spec.name] = _apply_plugin_vars_to_inventory(inv_spec, variables=spec.vars)

    return LoadedPlugin(
        name=plugin_name,
        active=active,
        status=status,
        source=source_label,
        module=spec.module,
        plugin_dir=plugin_dir,
        requires=combined_req,
        phases=tuple(phases_by_name.values()),
        commands=commands_by_name,
        inventory=tuple(inventory_by_name.values()),
    )


def resolve_profile_plugins(profile: Any) -> ResolvedPlugins:
    """Resolve all `profile.plugins` (source/manifest/inline) merged with direct `external_*` entries.

    Inactive plugins (`enabled: false` or gated by a disabled module) remain visible in
    `ResolvedPlugins.plugins` with `active=False` without touching disk, and uncached remote
    plugins report `status='uncached'` instead of crashing read-only commands.
    """
    raw_plugins: Sequence[PluginLoadSpec] = tuple(getattr(profile, "plugins", ()) or ())
    enabled_modules = set(getattr(profile, "enabled_modules", ()) or ())
    profile_str = _profile_path_str(profile)
    profile_dir = Path(profile_str).parent if profile_str else None
    cache_root = plugin_cache_root(profile)

    loaded: list[LoadedPlugin] = []
    seen_plugin_names: set[str] = set()
    for spec in raw_plugins:
        plugin = _load_one_plugin(
            spec, enabled_modules=enabled_modules, profile_dir=profile_dir, cache_root=cache_root
        )
        if plugin.name in seen_plugin_names:
            raise ValueError(f"Duplicate plugin name: {plugin.name!r}.")
        seen_plugin_names.add(plugin.name)
        loaded.append(plugin)

    active_plugins = [p for p in loaded if p.active]
    plugin_dirs = {p.name: p.plugin_dir for p in active_plugins if p.plugin_dir}
    merged_requires, sources_by_item = merge_plugin_requires([(p.name, p.requires) for p in active_plugins])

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

    return ResolvedPlugins(
        plugins=tuple(loaded),
        requires=merged_requires,
        phases=tuple(phases_out),
        commands=commands_out,
        inventory=tuple(inv_out),
        phase_sources=phase_sources,
        sources_by_item=sources_by_item,
        plugin_dirs=plugin_dirs,
    )


def run_fetch_plugins_phase(
    profile: Any,
    *,
    dry_run: bool,
    runner: Runner | None = None,
    only: Sequence[str] = (),
) -> PhaseResult:
    """Clone or update cached `github:` plugins under `<cache_dir>/plugins/` before brew/python sync."""
    raw_plugins: Sequence[PluginLoadSpec] = tuple(getattr(profile, "plugins", ()) or ())
    enabled_modules = set(getattr(profile, "enabled_modules", ()) or ())
    cache_root = plugin_cache_root(profile)
    run = system_runner if runner is None else runner
    only_set = set(only)
    actions: list[str] = []
    failures: list[str] = []

    remote_specs: list[tuple[str, str, str, str]] = []
    for spec in raw_plugins:
        if not (spec.enabled and (spec.module is None or spec.module in enabled_modules)):
            continue
        if not spec.source or not spec.source.startswith("github:"):
            continue
        owner, repo, ref = _parse_github_source(spec.source)
        name = spec.name or repo
        if only_set and name not in only_set and repo not in only_set:
            continue
        remote_specs.append((name, owner, repo, ref))

    if not remote_specs:
        return PhaseResult(name="plugins-fetch", status="ok", message="No remote GitHub plugins to fetch.")

    if not dry_run:
        cache_root.mkdir(parents=True, exist_ok=True)
    for name, owner, repo, ref in remote_specs:
        checkout = _github_checkout_dir(cache_root, owner, repo)
        url = f"https://github.com/{owner}/{repo}.git"
        if (checkout / ".git").exists():
            actions.append(f"update {name} ({owner}/{repo}@{ref}) in {checkout}")
            if dry_run:
                continue
            fetched = run(["git", "-C", str(checkout), "fetch", "--depth", "1", "origin", ref], capture=True, timeout=300)
            if not succeeded(fetched):
                failures.append(f"{name}: {describe_failure(fetched)}")
                continue
            checked = run(["git", "-C", str(checkout), "checkout", "--force", "FETCH_HEAD"], capture=True, timeout=120)
            if not succeeded(checked):
                failures.append(f"{name}: {describe_failure(checked)}")
        else:
            actions.append(f"clone {name} ({owner}/{repo}@{ref}) into {checkout}")
            if dry_run:
                continue
            cloned = run(
                ["git", "clone", "--depth", "1", "--branch", ref, url, str(checkout)],
                capture=True,
                timeout=300,
            )
            if not succeeded(cloned):
                # Fallback for raw commit SHAs where `--branch <sha>` is rejected by git clone.
                cloned = run(["git", "clone", "--depth", "1", url, str(checkout)], capture=True, timeout=300)
                if not succeeded(cloned):
                    failures.append(f"{name}: {describe_failure(cloned)}")
                    continue
                fetched = run(["git", "-C", str(checkout), "fetch", "--depth", "1", "origin", ref], capture=True, timeout=300)
                if not succeeded(fetched):
                    failures.append(f"{name}: {describe_failure(fetched)}")
                    continue
                checked = run(["git", "-C", str(checkout), "checkout", "--force", "FETCH_HEAD"], capture=True, timeout=120)
                if not succeeded(checked):
                    failures.append(f"{name}: {describe_failure(checked)}")

    if failures:
        return PhaseResult(
            name="plugins-fetch",
            status="failed",
            message="; ".join(failures),
            actions=tuple(actions),
            exit_code=1,
        )
    return PhaseResult(name="plugins-fetch", status="changed" if actions else "ok", actions=tuple(actions))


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
        return _parse_github_source(src)[1]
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
    """Validate and add a single-source plugin entry to the profile file."""
    spec = PluginLoadSpec(source=source, name=name, module=module)
    store = ResourceStore(ResourceSpec(path=profile_path, codec=_profile_codec(profile_path)))
    rev = store.read()
    doc = dict(rev.value)
    plugins = list(doc.get("plugins") or [])
    target_name = _derive_fallback_plugin_name(spec)
    if any(_entry_name(item) == target_name for item in plugins if isinstance(item, Mapping)):
        raise ValueError(f"Plugin {target_name!r} is already declared in {profile_path}.")
    entry: dict[str, Any] = {"source": spec.source}
    if name is not None:
        entry["name"] = name
    if module is not None:
        entry["module"] = module
    plugins.append(entry)
    doc["plugins"] = plugins
    store.save(doc, expected_rev=rev.rev)
    return {"action": "added", "name": target_name, "source": spec.source, "module": module}


def remove_plugin_from_profile(profile_path: Path, name: str) -> dict[str, Any]:
    """Remove a plugin entry matching `name` from the profile file."""
    store = ResourceStore(ResourceSpec(path=profile_path, codec=_profile_codec(profile_path)))
    rev = store.read()
    doc = dict(rev.value)
    plugins = list(doc.get("plugins") or [])
    kept = [item for item in plugins if not (isinstance(item, Mapping) and _entry_name(item) == name)]
    if len(kept) == len(plugins):
        raise ValueError(f"Plugin {name!r} not found in {profile_path}.")
    doc["plugins"] = kept
    store.save(doc, expected_rev=rev.rev)
    return {"action": "removed", "name": name}


def set_plugin_enabled_in_profile(profile_path: Path, name: str, *, enabled: bool) -> dict[str, Any]:
    """Toggle `enabled` on a plugin entry matching `name` in the profile file."""
    store = ResourceStore(ResourceSpec(path=profile_path, codec=_profile_codec(profile_path)))
    rev = store.read()
    doc = dict(rev.value)
    plugins = [dict(item) if isinstance(item, Mapping) else item for item in (doc.get("plugins") or [])]
    found = False
    for item in plugins:
        if isinstance(item, dict) and _entry_name(item) == name:
            item["enabled"] = enabled
            found = True
            break
    if not found:
        raise ValueError(f"Plugin {name!r} not found in {profile_path}.")
    doc["plugins"] = plugins
    store.save(doc, expected_rev=rev.rev)
    return {"action": "enabled" if enabled else "disabled", "name": name, "enabled": enabled}


def _resolved_dirs_for(profile: Any) -> dict[str, str]:
    try:
        return resolve_profile_plugins(profile).plugin_dirs
    except (OSError, ValueError):
        return {}


def run_external_phase(
    spec: ExternalPhaseSpec,
    profile: Any,
    *,
    dry_run: bool = False,
    runner: Runner | None = None,
) -> PhaseResult:
    """Execute one profile-declared external phase and normalize its output into a PhaseResult."""
    plugin_dirs = _resolved_dirs_for(profile)
    extra_vars = {f"plugin_dir:{pname}": pdir for pname, pdir in plugin_dirs.items()}
    argv = expand_argv(spec.argv, profile, extra_vars=extra_vars)
    installed, probe_bin = _check_binary(spec.when_installed, argv, profile)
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
    run = system_runner if runner is None else runner
    try:
        proc = run(full_argv, env=env, capture=True, timeout=spec.timeout_s)
    except OSError as exc:
        return PhaseResult(name=spec.name, status="failed", message=f"{type(exc).__name__}: {exc}", exit_code=1)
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


def merge_phase_order(
    builtin: Sequence[PhaseSpec],
    external: Sequence[ExternalPhaseSpec],
) -> list[PhaseSpec | ExternalPhaseSpec]:
    """Merge built-in and external phases honoring `before` / `after` anchors with cycle detection.

    Uses a stable topological sort that preserves built-in order and external declaration order
    whenever constraints do not require reordering.
    """
    all_specs: list[PhaseSpec | ExternalPhaseSpec] = [*builtin, *external]
    by_name: dict[str, PhaseSpec | ExternalPhaseSpec] = {}
    order_index: dict[str, int] = {}
    for idx, spec in enumerate(all_specs):
        if spec.name in by_name:
            raise ValueError(f"Duplicate phase name: {spec.name!r}.")
        by_name[spec.name] = spec
        order_index[spec.name] = idx

    # Build directed edges u -> v meaning u must run before v.
    edges: dict[str, set[str]] = {name: set() for name in by_name}
    indegree: dict[str, int] = {name: 0 for name in by_name}

    def add_edge(u: str, v: str) -> None:
        if v not in edges[u]:
            edges[u].add(v)
            indegree[v] += 1

    # Preserve built-in relative order.
    for prev_spec, next_spec in zip(builtin, builtin[1:]):
        add_edge(prev_spec.name, next_spec.name)

    # Track effective anchor position so anchored external phases slot directly next to their anchor
    # rather than drifting to the end of the list.
    rank: dict[str, tuple[float, int]] = {}
    for idx, spec in enumerate(builtin):
        rank[spec.name] = (float(idx), 0)

    ext_list = list(external)
    for ext_idx, spec in enumerate(ext_list):
        if spec.after is not None:
            if spec.after not in by_name:
                raise ValueError(f"External phase {spec.name!r} references unknown 'after' anchor {spec.after!r}.")
            add_edge(spec.after, spec.name)
        if spec.before is not None:
            if spec.before not in by_name:
                raise ValueError(f"External phase {spec.name!r} references unknown 'before' anchor {spec.before!r}.")
            add_edge(spec.name, spec.before)

    # Preserve declaration order among external phases sharing the same anchor pair or unanchored.
    for i, first in enumerate(ext_list):
        for second in ext_list[i + 1:]:
            if (first.after, first.before) == (second.after, second.before):
                add_edge(first.name, second.name)

    # Compute priority keys so anchored external phases run right after/before their anchor.
    # Resolve priority iteratively for chained external anchors.
    builtin_pos = {spec.name: float(idx) for idx, spec in enumerate(builtin)}
    resolved_pos: dict[str, float] = dict(builtin_pos)
    for _ in range(len(ext_list) + 1):
        progressed = False
        for ext_idx, spec in enumerate(ext_list):
            if spec.name in resolved_pos:
                continue
            eps = 1e-4 * (ext_idx + 1)
            if spec.after in resolved_pos and (spec.before is None or spec.before in resolved_pos):
                pos = resolved_pos[spec.after] + eps
                if spec.before in resolved_pos and pos >= resolved_pos[spec.before]:
                    pos = (resolved_pos[spec.after] + resolved_pos[spec.before]) / 2.0
                resolved_pos[spec.name] = pos
                progressed = True
            elif spec.before in resolved_pos and spec.after is None:
                resolved_pos[spec.name] = resolved_pos[spec.before] - 0.5 + eps
                progressed = True
        if not progressed:
            break

    base_end = float(len(builtin))
    for ext_idx, spec in enumerate(ext_list):
        pos = resolved_pos.get(spec.name, base_end + float(ext_idx))
        rank[spec.name] = (pos, order_index[spec.name])

    # Kahn's algorithm picking the lowest rank among zero-indegree nodes.
    ready = sorted((name for name, deg in indegree.items() if deg == 0), key=lambda n: rank[n])
    ordered: list[PhaseSpec | ExternalPhaseSpec] = []
    while ready:
        current = ready.pop(0)
        ordered.append(by_name[current])
        for nxt in edges[current]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                ready.append(nxt)
        ready.sort(key=lambda n: rank[n])

    if len(ordered) != len(all_specs):
        stuck = sorted(name for name, deg in indegree.items() if deg > 0)
        raise ValueError(f"Cycle detected in phase ordering anchors involving: {', '.join(stuck)}.")
    return ordered
