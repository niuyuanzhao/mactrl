"""Typed declaration of the Rime overlay: upstream sources, file lists, invariants, local roots, helper."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import re

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from mpcore.paths import default_state_dir_str
from mpcore.resource import ResourceSpec, SnapshotLoader

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_BRANCH = re.compile(r"[A-Za-z0-9._/-]+")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_BREW_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9@._+/-]*")
_MiB = 1024 * 1024
# Directories that macOS may sync to iCloud Drive; assets and generated trees never live there.
_SYNCED_HOME_DIRS = ("Documents", "Desktop", "Library/Mobile Documents")
# Subdirectories of asset_root that RimeAssets writes and prunes; nothing else may live there.
_ASSET_SUBDIRS = ("cache", "staging", "vendor")
# Legacy `--root PATH` layout (context-pinyinctl.sh): ROOT/Rime and ROOT/rime-context-rerank.
ROOT_RIME_DIR = "Rime"
ROOT_HELPER_DIR = "rime-context-rerank"


def _relative(value: str, field: str) -> str:
    path = PurePosixPath(value)
    if not value or "\x00" in value or "\\" in value or path.is_absolute() or ".." in path.parts or "." in path.parts:
        raise ValueError(f"{field} must be a relative path without traversal.")
    return value


def _name(value: str, field: str) -> str:
    if "/" in value:
        raise ValueError(f"{field} must be a single path component.")
    return _relative(value, field)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class GithubRef(_Model):
    """Repository and branch whose head commit gates re-downloading a branch archive."""

    repo: str
    branch: str

    @field_validator("repo")
    @classmethod
    def _repo(cls, value: str) -> str:
        if not _REPO.fullmatch(value):
            raise ValueError("repo must look like 'owner/name'.")
        return value

    @field_validator("branch")
    @classmethod
    def _branch(cls, value: str) -> str:
        if not _BRANCH.fullmatch(value) or ".." in value:
            raise ValueError("branch contains unsupported characters.")
        return value


class _Download(_Model):
    url: str
    cache_name: str
    sha256: str | None = None
    max_bytes: int = Field(default=512 * _MiB, gt=0)

    @field_validator("url")
    @classmethod
    def _url(cls, value: str) -> str:
        if not value.startswith("https://"):
            raise ValueError("Upstream URLs must use https.")
        return value

    @field_validator("cache_name")
    @classmethod
    def _cache_name(cls, value: str) -> str:
        return _name(value, "cache_name")

    @field_validator("sha256")
    @classmethod
    def _sha(cls, value: str | None) -> str | None:
        if value is not None and not _SHA256.fullmatch(value):
            raise ValueError("sha256 must be 64 lowercase hex digits.")
        return value


class _Archive(_Download):
    github: GithubRef | None = None
    vendor: str
    allowlist: list[str] = Field(min_length=1)

    @field_validator("vendor")
    @classmethod
    def _vendor(cls, value: str) -> str:
        return _name(value, "vendor")

    @field_validator("allowlist")
    @classmethod
    def _patterns(cls, value: list[str]) -> list[str]:
        return [_relative(item, "allowlist entry") for item in value]


class FrameworkSource(_Archive):
    """Schema/Lua framework archive (rime-ice): what to keep from the archive and what to compose."""

    mirror_dirs: list[str] = Field(default_factory=list)
    copy_files: list[str] = Field(default_factory=list)
    copy_dir_files: dict[str, list[str]] = Field(default_factory=dict)

    @field_validator("mirror_dirs", "copy_files")
    @classmethod
    def _paths(cls, value: list[str]) -> list[str]:
        return [_relative(item, "framework path") for item in value]

    @field_validator("copy_dir_files")
    @classmethod
    def _dir_files(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        for directory, patterns in value.items():
            _relative(directory, "copy_dir_files directory")
            for pattern in patterns:
                _name(pattern, "copy_dir_files pattern")
        return value


class DictionarySource(_Archive):
    """Word-list archive (rime-frost) whose tables replace same-named framework tables."""

    target_dir: str = "cn_dicts"
    file_glob: str = "*.dict.yaml"
    license_as: str | None = None

    @field_validator("target_dir")
    @classmethod
    def _target(cls, value: str) -> str:
        return _relative(value, "target_dir")

    @field_validator("file_glob")
    @classmethod
    def _glob(cls, value: str) -> str:
        return _name(value, "file_glob")

    @field_validator("license_as")
    @classmethod
    def _license(cls, value: str | None) -> str | None:
        return None if value is None else _name(value, "license_as")


class GrammarSource(_Download):
    """Release asset installed directly into the Rime user directory (octagram grammar)."""

    install_name: str
    max_bytes: int = Field(default=1024 * _MiB, gt=0)

    @field_validator("install_name")
    @classmethod
    def _install(cls, value: str) -> str:
        return _name(value, "install_name")


class MinInt(_Model):
    key: str
    minimum: int


class Invariant(_Model):
    """Text-level check on a composed file; Rime YAML is validated by librime, not by a YAML parser."""

    path: str
    contains: list[str] = Field(default_factory=list)
    min_int: MinInt | None = None

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        return _relative(value, "invariant path")


class DeployRules(_Model):
    """Which source paths are mirrored into the Rime directory; everything else there is left alone."""

    managed_dirs: list[str]
    managed_files: list[str]
    preserve: list[str] = Field(default_factory=list)

    @field_validator("managed_dirs", "managed_files", "preserve")
    @classmethod
    def _names(cls, value: list[str]) -> list[str]:
        return [_name(item, "deploy entry") for item in value]


def _label(value: str) -> str:
    if not _LABEL.fullmatch(value) or ".." in value:
        raise ValueError(f"invalid launchd label: {value!r}")
    return value


class HelperSettings(_Model):
    """Opt-in resident rerank helper: its LaunchAgent, interpreter, and state directory.

    ``state_dir`` holds ``helper.log`` (the agent's stdout/stderr) and ``helper.pid`` (a helper
    started without the LaunchAgent). ``retired_labels`` are older agents for the same request
    files; installing this agent unloads and deletes them so two helpers never answer at once.
    """

    label: str = "org.macos-platform.rime-rerank"
    retired_labels: list[str] = Field(default_factory=list)
    plist_dir: str = "~/Library/LaunchAgents"
    state_dir: str = default_state_dir_str("rime", "helper")
    python: str
    anchor: str | None = None
    environment: dict[str, str] = Field(default_factory=dict)
    backend: str = "gen:im-model"
    gateway_url: str | None = None
    request_path: str | None = None
    response_path: str | None = None
    verbose: bool = True
    throttle_interval: int = Field(default=10, gt=0)
    log_lines: int = Field(default=80, gt=0)

    @field_validator("label")
    @classmethod
    def _check_label(cls, value: str) -> str:
        return _label(value)

    @field_validator("retired_labels")
    @classmethod
    def _check_retired(cls, value: list[str]) -> list[str]:
        return [_label(item) for item in value]

    @model_validator(mode="after")
    def _distinct(self) -> HelperSettings:
        if self.label in self.retired_labels:
            raise ValueError("helper.label must not also be a retired label.")
        return self


class RimeSettings(_Model):
    """Complete Rime module declaration; paths are absolute after ``load_rime_settings``."""

    rime_dir: str = "~/Library/Rime"
    asset_root: str
    source_dir: str
    overlay_dirs: list[str] = Field(default_factory=list)
    squirrel_app: str = "/Library/Input Methods/Squirrel.app"
    shared_data_dir: str | None = None
    rime_deployer: str | None = None
    ax_probe: str | None = None
    brew_formulae: list[str] = Field(default_factory=lambda: ["librime"])
    brew_casks: list[str] = Field(default_factory=lambda: ["squirrel-app"])
    framework: FrameworkSource
    dictionaries: DictionarySource | None = None
    grammar: GrammarSource | None = None
    protected_overlay: list[str] = Field(default_factory=list)
    invariants: list[Invariant] = Field(default_factory=list)
    deploy: DeployRules
    helper: HelperSettings | None = None
    ensure_squirrel_running: bool = True
    restart_input_method: bool = False
    http_timeout_s: float = Field(default=30.0, gt=0, le=600)

    @field_validator("protected_overlay")
    @classmethod
    def _protected(cls, value: list[str]) -> list[str]:
        return [_relative(item, "protected_overlay entry") for item in value]

    @field_validator("brew_formulae", "brew_casks")
    @classmethod
    def _brew_names(cls, value: list[str]) -> list[str]:
        for name in value:
            if not _BREW_NAME.fullmatch(name):
                raise ValueError(f"invalid Homebrew package name: {name!r}")
        return value

    @model_validator(mode="after")
    def _roots(self) -> RimeSettings:
        rime, assets, source = Path(self.rime_dir), Path(self.asset_root), Path(self.source_dir)
        if not all(root.is_absolute() for root in (rime, assets, source)):
            return self

        def nested(first: Path, second: Path) -> bool:
            return first == second or first.is_relative_to(second) or second.is_relative_to(first)

        # source_dir is rotated wholesale and rime_dir is mirrored into, so nothing may live inside
        # either. rime_dir may sit inside asset_root (the legacy --root layout, ROOT/Rime beside
        # ROOT/cache) as long as it stays clear of the subdirectories RimeAssets owns.
        if nested(source, rime) or nested(source, assets) or rime == assets or assets.is_relative_to(rime):
            raise ValueError("rime_dir, asset_root and source_dir must not overlap.")
        if rime.is_relative_to(assets):
            first = rime.relative_to(assets).parts[0]
            if first in _ASSET_SUBDIRS or first.startswith("."):
                raise ValueError("rime_dir, asset_root and source_dir must not overlap.")
        return self

    @property
    def shared_data(self) -> Path:
        """Squirrel's bundled shared data directory unless overridden."""
        return Path(self.shared_data_dir) if self.shared_data_dir else Path(self.squirrel_app) / "Contents/SharedSupport"


def _local_path(value: str, field: str, base: Path, home: Path, *, allow_synced: bool = False) -> str:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = base / path
    path = Path(os.path.normpath(path))  # lexical normalization; symlinks are not resolved
    if not allow_synced:
        for synced in _SYNCED_HOME_DIRS:
            if path == home / synced or path.is_relative_to(home / synced):
                raise ValueError(f"{field} must not live in an iCloud-synced folder ({synced}).")
    return str(path)


def load_rime_settings(path: Path, *, home: Path | None = None) -> RimeSettings:
    """Load the YAML/TOML/JSON declaration; relative paths resolve against the file's directory."""
    path = Path(path)
    codec = {".yaml": "yaml", ".yml": "yaml", ".toml": "toml", ".json": "json"}.get(path.suffix.lower())
    if codec is None:
        raise ValueError("Rime settings must be a .yaml, .yml, .toml or .json file.")
    raw: RimeSettings = SnapshotLoader(ResourceSpec(path=path, codec=codec, schema=RimeSettings)).load().value
    base = path.absolute().parent
    home = home or Path.home()
    update: dict[str, object] = {
        field: _local_path(getattr(raw, field), field, base, home)
        for field in ("rime_dir", "asset_root", "source_dir")
    }
    # overlay_dirs is read-only declarative config (commonly inside an iCloud config repo),
    # whereas rime_dir/asset_root/source_dir/helper.state_dir are mutable local trees.
    update["overlay_dirs"] = [
        _local_path(item, "overlay_dirs", base, home, allow_synced=True)
        for item in raw.overlay_dirs
    ]
    for field in ("ax_probe", "rime_deployer", "shared_data_dir"):
        value = getattr(raw, field)
        update[field] = None if value is None else _local_path(value, field, base, home)
    if raw.helper is not None:
        helper = raw.helper
        update["helper"] = {
            **helper.model_dump(),
            "state_dir": _local_path(helper.state_dir, "helper.state_dir", base, home),
            "plist_dir": _local_path(helper.plist_dir, "helper.plist_dir", base, home),
            "python": _executable(helper.python, "helper.python"),
            "anchor": None if helper.anchor is None else _executable(helper.anchor, "helper.anchor"),
        }
    return RimeSettings.model_validate({**raw.model_dump(), **update})


def _executable(value: str, field: str) -> str:
    """launchd runs ProgramArguments verbatim, so executables must be absolute after ``~`` expansion."""
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError(f"{field} must be an absolute path.")
    return os.path.normpath(path)


def reroot_settings(settings: RimeSettings, root: Path | str, *, home: Path | None = None) -> RimeSettings:
    """Apply the legacy ``--root PATH`` option to resolved settings.

    As ``context-pinyinctl.sh --root``: the Rime target becomes ``ROOT/Rime``; the download cache,
    staging and vendor trees become ``ROOT/cache``, ``ROOT/staging`` and ``ROOT/vendor`` (asset_root
    is ROOT); the helper runtime directory becomes ``ROOT/rime-context-rerank`` (its log, pidfile,
    and the AX probe under ``bin/``). The composed source tree, the LaunchAgent plist directory and
    label are not re-rooted, exactly as legacy left RIME_SOURCE_DIR and LAUNCH_AGENT alone.
    """
    if not str(root) or "\x00" in str(root):
        raise ValueError("--root needs a path.")
    rooted = Path(_local_path(str(Path(root).expanduser().absolute()), "--root", Path.cwd(), home or Path.home()))
    update: dict[str, object] = {"rime_dir": str(rooted / ROOT_RIME_DIR), "asset_root": str(rooted)}
    helper_dir = rooted / ROOT_HELPER_DIR
    if settings.ax_probe is not None:
        update["ax_probe"] = str(helper_dir / "bin" / Path(settings.ax_probe).name)
    if settings.helper is not None:
        update["helper"] = {**settings.helper.model_dump(), "state_dir": str(helper_dir)}
    return RimeSettings.model_validate({**settings.model_dump(), **update})
