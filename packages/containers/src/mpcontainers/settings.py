"""Profile section for the container module and its resolution into concrete stack declarations."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from mpcore.resource import ManifestError, ResourceSpec, SnapshotLoader

from .catalog import CATALOG_BY_NAME, CATALOG, build_default_stack_catalog, default_compose_dir
from .specs import (FileProjection, SecretProjection, StackPolicy, StackSpec, _SELECTOR, positive_finite,
                    validate_env_mapping, validate_relative_dir)

MODULE_NAME = "containers"
_PROFILE_CODECS = {".yaml": "yaml", ".yml": "yaml", ".json": "json", ".toml": "toml"}
_OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_TEMPLATE_PREFIXES = ("{home}", "{config_dir}", "{state_dir}", "{cache_dir}", "{local_bin}")
_TEMPLATE_TOKEN = re.compile(r"\{(home|config_dir|state_dir|cache_dir|local_bin)\}")


def _home_path(value: str) -> str:
    if not value.strip() or "\0" in value:
        raise ValueError("Path must be nonempty and contain no NUL.")
    if value.startswith("/") or value.startswith("~/") or value.startswith(_TEMPLATE_PREFIXES):
        return value
    raise ValueError("Path must be absolute, start with '~/', or start with a path template variable and contain no NUL.")


def expand_template(value: str, variables: Mapping[str, str]) -> str:
    """Replace supported ``{home}``, ``{config_dir}``, ``{state_dir}``, ``{cache_dir}``, ``{local_bin}`` placeholders."""
    if "{" not in value:
        return value
    return _TEMPLATE_TOKEN.sub(lambda match: variables.get(match.group(1), match.group(0)), value)


def template_variables(
    *,
    home: Path,
    state_dir: str,
    cache_dir: str,
    config_dir: Path | None = None,
) -> dict[str, str]:
    """Compute canonical path template variables for expanding container configs."""
    home_str = str(home)
    local_bin = str(home / ".local" / "bin")
    cfg_dir = str(config_dir) if config_dir is not None else home_str
    base = {"home": home_str, "local_bin": local_bin, "config_dir": cfg_dir}
    resolved_state = str(_expand(expand_template(state_dir, base), home))
    resolved_cache = str(_expand(expand_template(cache_dir, base), home))
    return {
        "home": home_str,
        "config_dir": cfg_dir,
        "state_dir": resolved_state,
        "cache_dir": resolved_cache,
        "local_bin": local_bin,
    }


class StackOverride(BaseModel):
    """Machine-specific opt-in and overrides for one catalog stack."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    module: str | None = None
    policy: StackPolicy | None = None
    compose_file: str | None = None
    env_file: str | None = None
    deploy_hook: list[str] = Field(default_factory=list)
    health_url: str | None = None
    env: dict[str, str] = Field(default_factory=dict)
    secret_projections: list[SecretProjection] = Field(default_factory=list)
    file_projections: list[FileProjection] = Field(default_factory=list)

    @field_validator("env")
    @classmethod
    def _env(cls, value: dict[str, str]) -> dict[str, str]:
        return validate_env_mapping(value)

    @field_validator("compose_file", "env_file")
    @classmethod
    def _compose(cls, value: str | None) -> str | None:
        return None if value is None else _home_path(value)


class StandaloneImage(BaseModel):
    """An image built outside Compose (for example a tunnel image started on demand), under the build policy."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    module: str | None = None
    context: str
    tag: str = Field(pattern=r"^[a-z0-9][a-z0-9._/-]*(?::[A-Za-z0-9_][A-Za-z0-9._-]{0,127})?$")
    dockerfile: str = "Dockerfile"
    owner: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    input_files: list[str] = Field(default_factory=list)
    build_command: list[str] = Field(default_factory=list)

    @field_validator("context")
    @classmethod
    def _context(cls, value: str) -> str:
        return _home_path(value)

    @field_validator("dockerfile")
    @classmethod
    def _dockerfile(cls, value: str) -> str:
        return validate_relative_dir(value)

    @field_validator("input_files")
    @classmethod
    def _inputs(cls, value: list[str]) -> list[str]:
        return [validate_relative_dir(item) for item in value]

    @field_validator("build_command")
    @classmethod
    def _command(cls, value: list[str]) -> list[str]:
        if value and (not value[0] or any("\0" in item for item in value)):
            raise ValueError("build_command must start with an executable and contain no NUL.")
        return value


@dataclass(frozen=True)
class ResolvedImage:
    """A standalone image with its context resolved to an absolute path."""

    name: str
    context: Path
    tag: str
    dockerfile: str
    owner: str
    input_files: tuple[str, ...]
    build_command: tuple[str, ...]
    enabled: bool


class LegacyMove(BaseModel):
    """Move one legacy data directory (relative to the legacy root) to a data-root-relative target."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, populate_by_name=True, frozen=True)

    source: str = Field(alias="from")
    target: str = Field(alias="to")

    @field_validator("source", "target")
    @classmethod
    def _relative(cls, value: str) -> str:
        return validate_relative_dir(value)


def _label_keys(value: list[str]) -> list[str]:
    if any(not label or any(c in label for c in "\"{}\0 \t\n") for label in value):
        raise ValueError("Owner labels must be plain label keys.")
    return value


class LegacySettings(BaseModel):
    """Cutover-only inputs of the previous installation.

    The old data root and its directory mapping, the old Compose project prefix, the old image ownership labels
    with the owners already rebuilt under the current labels, and the old update commands that recovery agents
    must not interrupt.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    data_root: str | None = None
    project_prefix: str | None = None
    moves: list[LegacyMove] = Field(default_factory=list)
    owner_labels: list[str] = Field(default_factory=list)
    migrated_owners: list[str] = Field(default_factory=list)
    keep_project_images: bool = True
    update_processes: list[str] = Field(default_factory=list)

    @field_validator("data_root")
    @classmethod
    def _root(cls, value: str | None) -> str | None:
        return None if value is None else _home_path(value)

    @field_validator("owner_labels")
    @classmethod
    def _owner_labels(cls, value: list[str]) -> list[str]:
        return _label_keys(value)

    @field_validator("migrated_owners")
    @classmethod
    def _owners(cls, value: list[str]) -> list[str]:
        if any(not _OWNER.fullmatch(owner) for owner in value):
            raise ValueError("Migrated owners must be owner label values.")
        return value

    @field_validator("update_processes")
    @classmethod
    def _processes(cls, value: list[str]) -> list[str]:
        return [_home_path(item) for item in value]

    @field_validator("project_prefix")
    @classmethod
    def _prefix(cls, value: str | None) -> str | None:
        if value is not None and not _SELECTOR.fullmatch(value):
            raise ValueError("Legacy project prefix must be a Compose project name prefix.")
        return value

    @model_validator(mode="after")
    def _disjoint(self) -> Self:
        def overlaps(paths: list[str]) -> bool:
            ordered = sorted(paths)
            return len(set(ordered)) != len(ordered) or any(
                b.startswith(a + "/") for a, b in zip(ordered, ordered[1:])
            )

        if overlaps([move.source for move in self.moves]) or overlaps([move.target for move in self.moves]):
            raise ValueError("Legacy moves must have distinct, non-nested sources and targets.")
        return self


class ContainersSettings(BaseModel):
    """The `containers` profile section: data root, runtime policy and per-stack opt-in."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    data_root: str | None = None
    compose_dir: str | None = None
    docker_context: str = "orbstack"
    orbstack_app: str = "/Applications/OrbStack.app"
    orbstack_cli_fallback: bool = True
    gui_start_wait_seconds: float = 25.0
    start_timeout_seconds: float = 90.0
    ready_timeout_seconds: float = 90.0
    build_max_age_days: int = Field(default=14, ge=1)
    project_prefix: str = "mactrl-"
    owner_labels: list[str] = Field(default_factory=lambda: ["org.macos-platform.owner"])
    keep_images: list[str] = Field(default_factory=list)
    host_tz: str | None = None
    completions_dir: str | None = None
    daemon_config: dict[str, Any] = Field(default_factory=lambda: {"features": {"buildkit": True}})
    cli_config_patch: dict[str, Any] = Field(default_factory=dict)
    env: dict[str, str] = Field(default_factory=dict)
    stacks: dict[str, StackOverride] = Field(default_factory=dict)
    images: dict[str, StandaloneImage] = Field(default_factory=dict)
    legacy: LegacySettings = Field(default_factory=LegacySettings)

    @field_validator("data_root", "compose_dir", "completions_dir")
    @classmethod
    def _paths(cls, value: str | None) -> str | None:
        return None if value is None else _home_path(value)

    @field_validator("orbstack_app")
    @classmethod
    def _app(cls, value: str) -> str:
        if not value.startswith("/") or "\0" in value:
            raise ValueError("OrbStack application path must be absolute.")
        return value

    @field_validator("gui_start_wait_seconds", "start_timeout_seconds", "ready_timeout_seconds")
    @classmethod
    def _timeouts(cls, value: float, info) -> float:
        return positive_finite(value, info.field_name)

    @field_validator("docker_context", "project_prefix")
    @classmethod
    def _selector(cls, value: str) -> str:
        if not _SELECTOR.fullmatch(value):
            raise ValueError("Invalid Docker context or Compose project prefix.")
        return value

    @field_validator("owner_labels")
    @classmethod
    def _labels(cls, value: list[str]) -> list[str]:
        return _label_keys(value)

    @field_validator("keep_images")
    @classmethod
    def _keep_images(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            if not isinstance(item, str) or not item.strip() or "\0" in item:
                raise ValueError("keep_images entries must be nonempty strings without NUL.")
            cleaned.append(item.strip())
        return cleaned

    @field_validator("env")
    @classmethod
    def _env(cls, value: dict[str, str]) -> dict[str, str]:
        return validate_env_mapping(value)

    @field_validator("images")
    @classmethod
    def _image_names(cls, value: dict[str, StandaloneImage]) -> dict[str, StandaloneImage]:
        for name in value:
            if not _SELECTOR.fullmatch(name) or name in CATALOG_BY_NAME:
                raise ValueError("Image names must be identifiers distinct from stack names.")
        return value

    @field_validator("stacks")
    @classmethod
    def _known(cls, value: dict[str, StackOverride]) -> dict[str, StackOverride]:
        unknown = sorted(value.keys() - CATALOG_BY_NAME.keys())
        if unknown:
            raise ValueError(f"Unknown container stack(s): {', '.join(unknown)}.")
        return value


class ProfileView(BaseModel):
    """The profile fields this module reads; other profile sections are ignored here."""

    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)

    state_dir: str
    cache_dir: str
    enabled_modules: list[str] = Field(default_factory=list)
    containers: ContainersSettings | None = None
    config_dir: str | None = None


@dataclass(frozen=True)
class ResolvedContainers:
    """Concrete paths and stack declarations derived from one profile."""

    settings: ContainersSettings
    home: Path
    data_root: Path
    cache_dir: Path
    compose_dir: Path
    host_tz: str
    stacks: tuple[StackSpec, ...]
    images: tuple[ResolvedImage, ...] = ()
    config_dir: Path | None = None
    legacy_root: Path | None = None

    @property
    def enabled_stacks(self) -> tuple[StackSpec, ...]:
        return tuple(stack for stack in self.stacks if stack.enabled)

    def stack(self, name: str) -> StackSpec:
        for stack in self.stacks:
            if stack.name == name:
                return stack
        raise KeyError(f"Unknown container stack: {name}")

    @property
    def enabled_images(self) -> tuple[ResolvedImage, ...]:
        return tuple(image for image in self.images if image.enabled)

    @property
    def lock_dir(self) -> Path:
        return self.data_root / ".locks"

    @property
    def build_record_dir(self) -> Path:
        return self.data_root / ".buildfp"

    @property
    def deploy_state_root(self) -> Path:
        return self.data_root / ".deploy"

    def frontdoor_service(self, name: str) -> str | None:
        entry = CATALOG_BY_NAME.get(name)
        return None if entry is None else entry.frontdoor_service


def detect_host_tz(
    override: str | None = None, *, environ: Mapping[str, str] | None = None,
    readlink: Callable[[str], str] = os.readlink,
) -> str:
    """Return the IANA zone of the host: explicit override, HOST_TZ, the /etc/localtime link, else UTC."""
    for candidate in (override, (os.environ if environ is None else environ).get("HOST_TZ")):
        if candidate:
            return candidate
    try:
        target = readlink("/etc/localtime")
    except OSError:
        return "UTC"
    _, found, zone = target.partition("/zoneinfo/")
    return zone if found and zone else "UTC"


def _expand(value: str, home: Path) -> Path:
    return home / value[2:] if value.startswith("~/") else Path(value)


def _expand_path_template(value: str, home: Path, variables: Mapping[str, str]) -> Path:
    return _expand(expand_template(value, variables), home)


def _expand_secret_projection(proj: SecretProjection, variables: Mapping[str, str]) -> SecretProjection:
    updates: dict[str, Any] = {}
    new_target = expand_template(proj.target_dir, variables)
    if new_target != proj.target_dir:
        updates["target_dir"] = new_target
    if proj.secret is not None:
        new_loc = expand_template(proj.secret.location, variables)
        if new_loc != proj.secret.location:
            updates["secret"] = proj.secret.model_copy(update={"location": new_loc})
    return proj.model_copy(update=updates) if updates else proj


def _expand_file_projection(proj: FileProjection, variables: Mapping[str, str]) -> FileProjection:
    new_source = expand_template(proj.source, variables)
    new_target = expand_template(proj.target_rel, variables)
    if new_source != proj.source or new_target != proj.target_rel:
        return proj.model_copy(update={"source": new_source, "target_rel": new_target})
    return proj


def _real_compose_path(path: Path) -> Path:
    # Compose resolves relative build contexts lexically from the file's directory; a symlinked directory
    # (for example a Homebrew opt/ or share/ alias) would point them outside the source tree.
    return Path(os.path.realpath(path.parent)) / path.name


def module_enabled(view: ProfileView) -> bool:
    """The container module acts only when its section exists and the module is enabled."""
    return view.containers is not None and MODULE_NAME in view.enabled_modules


def resolve_profile(
    view: ProfileView, *, home: Path | None = None, environ: Mapping[str, str] | None = None,
    readlink: Callable[[str], str] = os.readlink,
) -> ResolvedContainers:
    """Resolve data root, compose directory, HOST_TZ and enabled stack declarations from a profile view."""
    if view.containers is None:
        raise ValueError("The profile has no containers section.")
    settings = view.containers
    home_dir = Path.home() if home is None else home
    cfg_dir = _expand(view.config_dir, home_dir) if view.config_dir else None
    variables = template_variables(
        home=home_dir, state_dir=view.state_dir, cache_dir=view.cache_dir, config_dir=cfg_dir,
    )
    data_root = (
        _expand_path_template(settings.data_root, home_dir, variables)
        if settings.data_root
        else (Path(variables["state_dir"]) / "containers")
    )
    compose_dir = (
        Path(os.path.realpath(_expand_path_template(settings.compose_dir, home_dir, variables)))
        if settings.compose_dir
        else default_compose_dir()
    )
    legacy_root = (
        _expand_path_template(settings.legacy.data_root, home_dir, variables)
        if settings.legacy.data_root
        else None
    )
    shared_env = {k: expand_template(v, variables) for k, v in settings.env.items()}
    modules = set(view.enabled_modules)
    enabled = frozenset(
        name for name, item in settings.stacks.items()
        if item.enabled and (item.module is None or item.module in modules)
    )
    overrides: dict[str, dict[str, object]] = {}
    for name, item in settings.stacks.items():
        stack_env = {**shared_env, **{k: expand_template(v, variables) for k, v in item.env.items()}}
        fields: dict[str, object] = {
            "env": stack_env,
            "secret_projections": [_expand_secret_projection(p, variables) for p in item.secret_projections],
            "deploy_hook": [expand_template(arg, variables) for arg in item.deploy_hook],
        }
        if item.file_projections:
            fields["file_projections"] = [_expand_file_projection(p, variables) for p in item.file_projections]
        if item.policy is not None:
            fields["policy"] = item.policy
        if item.compose_file is not None:
            fields["compose_file"] = _real_compose_path(
                _expand_path_template(item.compose_file, home_dir, variables)
            )
        if item.env_file is not None:
            fields["env_file"] = _expand_path_template(item.env_file, home_dir, variables)
        if item.health_url is not None:
            fields["health_url"] = item.health_url
        overrides[name] = fields
    for entry in CATALOG:
        overrides.setdefault(entry.name, {"env": dict(shared_env)})
    stacks = build_default_stack_catalog(compose_dir, enabled=enabled, docker_context=settings.docker_context,
                                         overrides=overrides)
    images = tuple(
        ResolvedImage(
            name=name,
            context=_expand_path_template(item.context, home_dir, variables),
            tag=item.tag,
            dockerfile=item.dockerfile,
            owner=item.owner,
            input_files=tuple(item.input_files),
            build_command=tuple(expand_template(arg, variables) for arg in item.build_command),
            enabled=item.enabled and (item.module is None or item.module in modules),
        )
        for name, item in settings.images.items()
    )
    expanded_completions = (
        str(_expand_path_template(settings.completions_dir, home_dir, variables))
        if settings.completions_dir
        else None
    )
    expanded_update_procs = [expand_template(p, variables) for p in settings.legacy.update_processes]
    effective_legacy = settings.legacy.model_copy(
        update={
            "data_root": str(legacy_root) if legacy_root is not None else None,
            "update_processes": expanded_update_procs,
        }
    )
    effective_settings = settings.model_copy(
        update={
            "data_root": str(data_root) if settings.data_root else None,
            "completions_dir": expanded_completions,
            "env": shared_env,
            "legacy": effective_legacy,
        }
    )
    return ResolvedContainers(
        settings=effective_settings, home=home_dir, data_root=data_root,
        cache_dir=Path(variables["cache_dir"]) / "containers", compose_dir=compose_dir,
        host_tz=detect_host_tz(settings.host_tz, environ=environ, readlink=readlink), stacks=tuple(stacks),
        images=images, config_dir=cfg_dir, legacy_root=legacy_root,
    )


def profile_view(profile: object) -> ProfileView:
    """Adapt a loaded profile object or mapping to the fields this module reads."""
    if isinstance(profile, ProfileView):
        return profile
    if isinstance(profile, Mapping):
        return ProfileView.model_validate(profile)
    fields = {name: getattr(profile, name) for name in ("state_dir", "cache_dir", "enabled_modules", "containers", "config_dir")
              if hasattr(profile, name)}
    containers = fields.get("containers")
    if isinstance(containers, BaseModel) and not isinstance(containers, ContainersSettings):
        fields["containers"] = containers.model_dump(by_alias=True)
    return ProfileView.model_validate(fields)


def load_profile_view(path: Path) -> ProfileView:
    """Read the module's fields from a YAML, JSON or TOML profile through the core snapshot loader."""
    target = Path(path).expanduser()
    codec = _PROFILE_CODECS.get(target.suffix.lower())
    if codec is None:
        raise ManifestError("Expected a .yaml, .yml, .json, or .toml profile.")
    view = SnapshotLoader(ResourceSpec(path=target, codec=codec, schema=ProfileView)).load().value
    if view.config_dir is None:
        view = view.model_copy(update={"config_dir": str(target.resolve().parent)})
    return view
