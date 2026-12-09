"""Declarations and observations for managed Compose stacks."""

import math
import os
import re
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from mpcore.credentials import SecretRef


_PROJECT_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
_SELECTOR = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._-]*")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_RELATIVE_DIR = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")

StackPolicy = Literal["build", "pull", "none", "manual-build"]


def _validate_path(value: object, *, required: bool = False) -> object:
    raw = os.fspath(value) if isinstance(value, os.PathLike) else value
    if isinstance(raw, str) and ("\0" in raw or (required and not raw)):
        raise ValueError("Path must be nonempty and contain no NUL.")
    return value


def positive_finite(value: object, name: str) -> float:
    """Return value as float when it is a positive finite number (bool excluded); raise ValueError otherwise."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive finite number.")
    return float(value)


def validate_env_mapping(value: dict[str, str]) -> dict[str, str]:
    """Accept identifier names and NUL-free values for a Compose interpolation environment."""
    for key, item in value.items():
        if not _ENV_NAME.fullmatch(key) or "\0" in item:
            raise ValueError("Environment names must be identifiers and values must contain no NUL.")
    return value


def validate_relative_dir(value: str) -> str:
    """Accept a normalized relative directory below a root; reject traversal and absolute paths."""
    if not _RELATIVE_DIR.fullmatch(value) or any(part in (".", "..") for part in value.split("/")):
        raise ValueError("Expected a normalized relative directory without '.' or '..' components.")
    return value


class BindMountSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, validate_assignment=True)

    target: Path
    format: Literal["json", "yaml", "text"] = "json"
    file_mode: int | None = None

    @field_validator("target", mode="before")
    @classmethod
    def _validate_target(cls, value: object) -> object:
        return _validate_path(value, required=True)

    @field_validator("file_mode", mode="before")
    @classmethod
    def _validate_file_mode(cls, value: object) -> object:
        if value is not None and not (type(value) is int and 0 <= value <= 0o777):
            raise ValueError("File mode must be an integer in 0..0o777.")
        return value


class SecretProjection(BaseModel):
    """Project one secret (resolved from a source or generated once) into a private file under the data root."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, frozen=True)

    secret: SecretRef | None = None
    generate_bytes: int | None = Field(default=None, ge=16, le=256)
    target_dir: str
    filename: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    render: Literal["dotenv", "raw"] = "dotenv"
    dotenv_key: str | None = None
    allow_missing: bool = False

    @field_validator("target_dir")
    @classmethod
    def _validate_target_dir(cls, value: str) -> str:
        return validate_relative_dir(value)

    @model_validator(mode="after")
    def _validate_render(self) -> Self:
        if (self.secret is None) == (self.generate_bytes is None):
            raise ValueError("Specify exactly one of secret or generate_bytes.")
        if self.render == "dotenv" and not (self.dotenv_key and _ENV_NAME.fullmatch(self.dotenv_key)):
            raise ValueError("dotenv projections need an identifier dotenv_key.")
        if self.render == "raw" and self.dotenv_key is not None:
            raise ValueError("raw projections take no dotenv_key.")
        return self


class FileProjection(BaseModel):
    """Project one static file into a relative path under the container data root."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, frozen=True)

    source: str
    target_rel: str
    file_mode: int = 0o644
    seed_only: bool = False

    @field_validator("source")
    @classmethod
    def _validate_source(cls, value: str) -> str:
        if not value.strip() or "\0" in value:
            raise ValueError("FileProjection source must be nonempty and contain no NUL.")
        return value

    @field_validator("target_rel")
    @classmethod
    def _validate_target_rel(cls, value: str) -> str:
        return validate_relative_dir(value)

    @field_validator("file_mode", mode="before")
    @classmethod
    def _validate_file_mode(cls, value: object) -> object:
        if not (type(value) is int and 0 <= value <= 0o777):
            raise ValueError("File mode must be an integer in 0..0o777.")
        return value


FileProjectionSpec = FileProjection


class StackSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, validate_assignment=True)

    name: str = Field(strict=True, frozen=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    compose_file: Path
    project_name: str | None = None
    docker_context: str | None = None
    env_file: Path | None = None
    services: list[str] = Field(default_factory=list)
    bind_mount_files: list[BindMountSpec] = Field(default_factory=list)
    optional: bool = Field(default=False, frozen=True)
    enabled: bool | None = Field(default=None, strict=True)
    policy: StackPolicy = "none"
    description: str = ""
    deploy_hook: list[str] = Field(default_factory=list)
    requires_deploy_hook: bool = False
    health_url: str | None = None
    env: dict[str, str] = Field(default_factory=dict)
    secret_projections: list[SecretProjection] = Field(default_factory=list)
    file_projections: list[FileProjection] = Field(default_factory=list)

    @field_validator("project_name")
    @classmethod
    def _validate_project_name(cls, value: str | None) -> str | None:
        if value is not None and not _PROJECT_NAME.fullmatch(value):
            raise ValueError("Invalid Compose project name.")
        return value

    @field_validator("docker_context", "services")
    @classmethod
    def _validate_selectors(cls, value: str | list[str] | None) -> str | list[str] | None:
        selectors = value if isinstance(value, list) else (() if value is None else (value,))
        if any(not _SELECTOR.fullmatch(item) for item in selectors):
            raise ValueError("Invalid Docker context or Compose service name.")
        return value

    @field_validator("compose_file", "env_file", mode="before")
    @classmethod
    def _validate_config_paths(cls, value: object) -> object:
        return _validate_path(value)

    @field_validator("env")
    @classmethod
    def _validate_stack_env(cls, value: dict[str, str]) -> dict[str, str]:
        return validate_env_mapping(value)

    @field_validator("deploy_hook")
    @classmethod
    def _validate_deploy_hook(cls, value: list[str]) -> list[str]:
        if value and (not value[0] or any("\0" in item for item in value)):
            raise ValueError("Deploy hook argv must start with an executable and contain no NUL.")
        return value

    @field_validator("health_url")
    @classmethod
    def _validate_health_url(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"https?://[^\s/]+(?:/\S*)?", value):
            raise ValueError("Health URL must be an absolute http(s) URL.")
        return value

    @model_validator(mode="after")
    def _resolve_enabled(self) -> Self:
        if self.enabled is None:
            object.__setattr__(self, "enabled", not self.optional)
        return self


class OrbStackStatus(BaseModel):
    app_running: bool
    docker_ready: bool
    status_unknown: bool = False
    vm_owner: str | None = None
    detail: str = ""


class ContainerObservation(BaseModel):
    stack: str
    running_services: list[str]
    image_digests: dict[str, str]
    healthy: bool
