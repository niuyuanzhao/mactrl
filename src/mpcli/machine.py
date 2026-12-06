"""Machine-management settings, resolved per-run paths, and declarative list-file I/O."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator

from mpcore.fs import ensure_local
from mpcore.resource import ResourceRevision, ResourceSpec, ResourceStore, SnapshotLoader
from mpcli.runner import Runner, system_runner

_Model = TypeVar("_Model", bound=BaseModel)
NODE_ROOT_PARTS = (".local", "share", "node")
RUST_ROOT_PARTS = (".local", "share", "rust")


class MachineConfigError(ValueError):
    """A machine phase needs a declaration that the profile does not provide."""


class MachineSettings(BaseModel):
    """Profile `machine:` section; relative directories resolve against the profile file."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    packages_dir: str | None = None
    shell_dir: str | None = None
    host_dir: str | None = None
    update_lock: str | None = None
    skip_phases: list[str] = Field(default_factory=list)

    @field_validator("packages_dir", "shell_dir", "host_dir", "update_lock")
    @classmethod
    def _directory(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or "\0" in value):
            raise ValueError("Directory path must be nonempty and contain no NUL bytes.")
        return value

    @field_validator("skip_phases")
    @classmethod
    def _nonempty_phase_names(cls, value: list[str]) -> list[str]:
        if any(not name or name != name.strip() or "\0" in name for name in value):
            raise ValueError("Phase names in skip_phases must be nonempty without whitespace.")
        return value

    def resolved(self, base: Path) -> MachineSettings:
        """Return a copy whose paths are absolute (relative ones anchored at base)."""
        def anchor(value: str | None) -> str | None:
            if value is None:
                return None
            path = Path(value).expanduser()
            return str(path if path.is_absolute() else (base / path).resolve())
        return self.model_copy(update={key: anchor(getattr(self, key))
                                       for key in ("packages_dir", "shell_dir", "host_dir", "update_lock")})


@dataclass(frozen=True)
class MachineContext:
    """Per-run view of the machine: user directories, declaration roots, runner, dry-run flag."""

    home: Path
    packages_dir: Path | None
    shell_dir: Path | None
    state_dir: Path
    cache_dir: Path
    runner: Runner
    dry_run: bool

    @property
    def local_bin(self) -> Path:
        """User executable directory placed first on PATH (`~/.local/bin`)."""
        return self.home / ".local" / "bin"

    @property
    def local_share(self) -> Path:
        """XDG data root used by the toolchains (`~/.local/share`)."""
        return self.home / ".local" / "share"

    @property
    def node_root(self) -> Path:
        """fnm data root (`~/.local/share/node`)."""
        return self.home.joinpath(*NODE_ROOT_PARTS)

    @property
    def npm_prefix(self) -> Path:
        """Global npm prefix outside Homebrew (`~/.local/share/node/npm-global`)."""
        return self.node_root / "npm-global"

    @property
    def rust_root(self) -> Path:
        """rustup and cargo root (`~/.local/share/rust`)."""
        return self.home.joinpath(*RUST_ROOT_PARTS)

    @property
    def user_applications(self) -> Path:
        """Per-user application folder (`~/Applications`)."""
        return self.home / "Applications"

    def package_file(self, name: str) -> Path:
        """Path of a declaration file in the packages directory; fails when none is declared."""
        if self.packages_dir is None:
            raise MachineConfigError("The profile declares no machine.packages_dir.")
        return self.packages_dir / name

    def shell_file(self, name: str) -> Path:
        """Path of a declaration file in the shell directory; fails when none is declared."""
        if self.shell_dir is None:
            raise MachineConfigError("The profile declares no machine.shell_dir.")
        return self.shell_dir / name


def machine_context(profile: Any, *, runner: Runner | None = None, dry_run: bool = False) -> MachineContext:
    """Build the run context from a PlatformProfile; HOME comes from the environment."""
    settings: MachineSettings = getattr(profile, "machine", None) or MachineSettings()
    home = Path.home()

    def absolute(value: str | None, field: str) -> Path | None:
        if value is None:
            return None
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise MachineConfigError(f"machine.{field} must be absolute after profile loading.")
        return path

    return MachineContext(
        home=home,
        packages_dir=absolute(settings.packages_dir, "packages_dir"),
        shell_dir=absolute(settings.shell_dir, "shell_dir"),
        state_dir=Path(profile.state_dir).expanduser() / "machine",
        cache_dir=Path(profile.cache_dir).expanduser() / "machine",
        runner=system_runner if runner is None else runner,
        dry_run=dry_run,
    )


def update_lock_path(profile: Any) -> Path:
    """Lock file held (flock) while `macctl apply` or `macctl sync` mutates the machine.

    Default `<state_dir>/machine/update.lock`; agents that must not act mid-update receive
    this path as `--update-lock`.
    """
    settings: MachineSettings = getattr(profile, "machine", None) or MachineSettings()
    if settings.update_lock:
        return Path(settings.update_lock).expanduser()
    return Path(profile.state_dir).expanduser() / "machine" / "update.lock"


def read_text_list(path: Path, *, required: bool = True) -> list[str]:
    """Read a one-entry-per-line list; `#` starts a comment (preserving URL `#fragment`); blank lines ignored."""
    ensure_local(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if required:
            raise MachineConfigError(f"Declaration file is missing: {path}") from None
        return []
    entries = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        entry = re.split(r"\s+#", stripped, maxsplit=1)[0].strip()
        if entry:
            entries.append(entry)
    return entries


def load_declaration(path: Path, schema: type[_Model]) -> ResourceRevision:
    """Load and validate a TOML declaration; the revision's `value` is a schema instance."""
    return SnapshotLoader(ResourceSpec(path=path, codec="toml", schema=schema)).load()


def save_declaration(path: Path, value: BaseModel, schema: type[BaseModel], *, expected_rev: str) -> ResourceRevision:
    """Replace a TOML declaration under its lock, rejecting a concurrent newer revision."""
    return ResourceStore(ResourceSpec(path=path, codec="toml", schema=schema)).save(
        value.model_dump(mode="json"), expected_rev=expected_rev)


def stable_executable(path: Path) -> Path:
    """Map `<prefix>/Cellar/<formula>/<version>/rest` to `<prefix>/opt/<formula>/rest` when present.

    Recorded interpreter paths must survive `brew upgrade` + `brew cleanup`, which delete
    versioned Cellar directories.
    """
    parts = path.parts
    if "Cellar" in parts:
        index = parts.index("Cellar")
        if len(parts) > index + 3:
            candidate = Path(*parts[:index], "opt", parts[index + 1], *parts[index + 3:])
            if candidate.exists():
                return candidate
    return path
