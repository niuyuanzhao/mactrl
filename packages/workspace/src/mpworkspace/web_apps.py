"""Validated operator declarations for loopback WebApps and their listener topology."""

from __future__ import annotations

from collections.abc import Collection
import ipaddress
import logging
import os
from pathlib import Path
import re
import stat
from threading import Lock
from typing import Literal
from unicodedata import category
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
import yaml

from mpworkspace.proxy.settings import SubPortProxySpec, _has_proxy_path_traversal, all_subport_specs, default_subport_specs
from mpworkspace.serve_map import DEFAULT_SERVE_OFFSET, compute_serve_map

_LOG = logging.getLogger(__name__)
_RESERVED_SLUGS = frozenset({"workspace", *(spec.name for spec in default_subport_specs())})
_LOOPBACK_IPS = frozenset(map(ipaddress.ip_address, ("127.0.0.1", "::1")))


def validate_loopback_upstream(url: str, *, forbidden_ports: Collection[int] = ()) -> str:
    """Normalize an HTTP(S) loopback upstream, rejecting credentials and Workspace listeners."""
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url) or any(ch in url for ch in "\\?#"):
        raise ValueError("upstream_url must not contain whitespace, control characters, backslashes, a query or a fragment.")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
        raise ValueError("upstream_url must use HTTP(S) without credentials.")
    host = parts.hostname
    if not re.fullmatch(r"(?:\[[0-9a-fA-F:.]+\]|[a-zA-Z0-9.]+)(?::[0-9]+)?", parts.netloc):
        raise ValueError("upstream_url has an invalid authority.")
    if host != "localhost" and ipaddress.ip_address(host) not in _LOOPBACK_IPS:
        raise ValueError("upstream_url must target 127.0.0.1, ::1 or localhost.")
    port = parts.port if parts.port is not None else (443 if parts.scheme == "https" else 80)
    if port == 0 or port in forbidden_ports:
        raise ValueError("upstream_url must not target port 0 or a Workspace listener.")
    if _has_proxy_path_traversal(parts.path):
        raise ValueError("upstream_url has an invalid base path.")
    authority = f"[{ipaddress.ip_address(host)}]" if ":" in host else host
    if parts.port is not None:
        authority = f"{authority}:{port}"
    return urlunsplit((parts.scheme, authority, parts.path.rstrip("/"), "", ""))


class WebAppSpec(BaseModel):
    """One named app, mounted on the main origin or its own pair of listeners."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,47}$")
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=200)
    upstream_url: str
    mount: Literal["path", "subport"] = "path"
    strip_prefix: bool = Field(default=True, strict=True)
    port_offset: int | None = Field(default=None, ge=1, strict=True)
    serve_offset: int | None = Field(default=None, ge=1, strict=True)
    public_assets: tuple[str, ...] = ()
    health_path: str = "/"
    forward_cookies: bool = Field(default=False, strict=True)
    stream_max_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False, strict=True)
    pwa: bool = Field(default=True, strict=True)

    @field_validator("slug")
    @classmethod
    def _validate_slug(cls, slug: str) -> str:
        if slug in _RESERVED_SLUGS:
            raise ValueError("WebApp slug is reserved.")
        return slug

    @field_validator("upstream_url")
    @classmethod
    def _validate_upstream(cls, url: str) -> str:
        return validate_loopback_upstream(url)

    @field_validator("public_assets")
    @classmethod
    def _validate_public_assets(cls, assets: tuple[str, ...]) -> tuple[str, ...]:
        for path in assets:
            lower = path.lower()
            if (any(not part or part == "." for part in path.split("/")) or ".." in path
                    or _has_proxy_path_traversal(path) or any(ch in "*?#%" or category(ch) == "Cc" for ch in path)
                    or lower.endswith((".html", ".htm")) or lower == "api" or lower.startswith("api/")):
                raise ValueError("public_assets must contain exact, non-HTML files outside api/.")
        return assets

    @field_validator("health_path")
    @classmethod
    def _validate_health_path(cls, path: str) -> str:
        if (not path.startswith("/") or ".." in path or _has_proxy_path_traversal(path)
                or any(category(ch) == "Cc" for ch in path)):
            raise ValueError("health_path must be an absolute, non-traversing path.")
        return path

    @model_validator(mode="after")
    def _validate_mount(self) -> WebAppSpec:
        if self.mount == "subport" and (self.port_offset is None or self.serve_offset is None):
            raise ValueError("Sub-port apps require both port_offset and serve_offset.")
        if self.mount == "path" and (self.port_offset is not None or self.serve_offset is not None):
            raise ValueError("Path apps cannot set listener offsets.")
        return self

    def proxy_spec(self) -> SubPortProxySpec:
        """Project this declaration onto the shared relay; path apps do not bind the placeholder offsets."""
        path_mount = self.mount == "path"
        return SubPortProxySpec(
            name=self.slug, upstream_url=self.upstream_url,
            port_offset=self.port_offset if self.port_offset is not None else 1,
            serve_offset=self.serve_offset if self.serve_offset is not None else DEFAULT_SERVE_OFFSET,
            mount_prefix=f"/apps/{self.slug}" if path_mount else "",
            strip_prefix=path_mount and self.strip_prefix, public_assets=self.public_assets,
            strip_authorization=True, stream_max_seconds=self.stream_max_seconds,
            loopback_only=True, forward_cookies=self.forward_cookies,
        )


class WebAppsFile(BaseModel):
    """Versioned file payload; slugs are unique across both mount kinds."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    schema_version: Literal[1] = 1
    apps: tuple[WebAppSpec, ...] = ()

    @field_validator("schema_version", mode="before")
    @classmethod
    def _validate_version(cls, version: object) -> object:
        if type(version) is not int:
            raise ValueError("schema_version must be an integer.")
        return version

    @model_validator(mode="after")
    def _validate_slugs(self) -> WebAppsFile:
        if len({app.slug for app in self.apps}) != len(self.apps):
            raise ValueError("WebApp slugs must be unique.")
        return self


def resolve_web_apps_path(web_apps_file: str | Path | None, bundle_settings_file: str | Path | None) -> Path | None:
    """Resolve an explicit file or the web-apps.yaml sibling of a bundle settings file."""
    if web_apps_file is not None:
        return Path(web_apps_file).expanduser()
    if bundle_settings_file is not None:
        return Path(bundle_settings_file).expanduser().with_name("web-apps.yaml")
    return None


def _file_stamp(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def _validate_topology(apps: WebAppsFile, base_port: int | None, serve_offset: int) -> tuple[SubPortProxySpec, ...]:
    extra = tuple(app.proxy_spec() for app in apps.apps if app.mount == "subport")
    specs = all_subport_specs(extra)
    if base_port is not None and apps.apps:
        mappings = compute_serve_map(base_port, specs, serve_offset=serve_offset or DEFAULT_SERVE_OFFSET)
        forbidden = {port for entry in mappings for port in (entry.public_port, entry.local_port)}
        for app in apps.apps:
            validate_loopback_upstream(app.upstream_url, forbidden_ports=forbidden)
    return extra


class WebAppsRegistry:
    """Publish immutable, validated snapshots and retain the last good file across invalid edits."""

    def __init__(
        self, path: Path | None, *, base_port: int | None = None, serve_offset: int = DEFAULT_SERVE_OFFSET,
    ) -> None:
        self.path = path
        self._base_port = base_port
        self._serve_offset = serve_offset
        self._current = WebAppsFile()
        self._stamp: tuple[int, ...] | None = None
        self._loaded = False
        self._lock = Lock()

    def reload_if_changed(self) -> WebAppsFile:
        """Stat the local file, loading it only after changes and never publishing malformed contents."""
        if self.path is None:
            return self._current
        with self._lock:
            stamp = None
            try:
                info = self.path.stat()
                stamp = _file_stamp(info)
                if self._loaded and stamp == self._stamp:
                    return self._current
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("WebApp declarations must be a regular file.")
                text = self.path.read_text(encoding="utf-8")
                if _file_stamp(self.path.stat()) != stamp:
                    raise OSError("WebApp declarations changed while being read.")
                candidate = WebAppsFile.model_validate(yaml.safe_load(text))
                _validate_topology(candidate, self._base_port, self._serve_offset)
            except FileNotFoundError:
                candidate = WebAppsFile()
                if self._loaded and self._stamp is None:
                    return self._current
            except (OSError, ValueError, yaml.YAMLError, RecursionError) as exc:
                if not self._loaded:
                    raise ValueError(f"Invalid WebApp declarations in {self.path} ({type(exc).__name__}).") from None
                if stamp != self._stamp or stamp is None:
                    _LOG.warning("Keeping last good WebApp declarations from %s (%s).", self.path, type(exc).__name__)
                self._stamp = stamp
                return self._current
            self._stamp = stamp
            self._loaded = True
            self._current = candidate
            return candidate

    def path_apps(self) -> tuple[WebAppSpec, ...]:
        """Return current path-mounted declarations in file order."""
        return tuple(app for app in self.reload_if_changed().apps if app.mount == "path")

    def subport_apps(self) -> tuple[WebAppSpec, ...]:
        """Return current sub-port declarations in file order."""
        return tuple(app for app in self.reload_if_changed().apps if app.mount == "subport")

    def get_path_app(self, slug: str) -> WebAppSpec | None:
        """Resolve a path app by slug without treating sub-port apps as path mounts."""
        return next((app for app in self.path_apps() if app.slug == slug), None)

    def to_subport_specs(self, base_port: int) -> tuple[SubPortProxySpec, ...]:
        """Validate listener topology at base_port and return the declarative sub-port relay specs."""
        return _validate_topology(self.reload_if_changed(), base_port, self._serve_offset)
