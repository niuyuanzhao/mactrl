"""Where the shared compute engines live: one location and one version record per engine.

The workspace service, ``compute-ctl`` and the shell hints all resolve engines through this module, so
an upgrade that switches a record is seen by every consumer at once. Nothing here starts a process or
touches the network.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
from typing import Any

from mpcore.paths import brew_prefix, plugin_state_dir, state_dir

LEAN_TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.]+))?")
TOOLCHAIN_PREFIX = "leanprover--lean4---"
ENVIRONMENT_RECORD = "environment.json"


def lean_tag_key(tag: str) -> tuple[int, int, int, int, str]:
    """Sort key for Lean release tags: numeric, with a release after its own release candidates."""
    match = LEAN_TAG.fullmatch(tag)
    if match is None:
        return (-1, -1, -1, -1, tag)
    major, minor, patch, pre = match.groups()
    return (int(major), int(minor), int(patch), 0 if pre else 1, pre or "")


def pinned_lean_tag(project: Path | str) -> str:
    """Release tag in ``<project>/lean-toolchain`` (``v4.33.1``), or an empty string."""
    try:
        text = (Path(project) / "lean-toolchain").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""
    tag = text.rpartition(":")[2]
    return tag if LEAN_TAG.fullmatch(tag) else ""


@dataclass(frozen=True, slots=True)
class JuliaPaths:
    """Managed Julia tree: launcher state, one package depot, and versioned environments."""

    root: Path

    @property
    def launcher_state(self) -> Path:
        """Value of ``JULIAUP_DEPOT_PATH``; juliaup keeps its runtimes in ``juliaup/`` below it."""
        return self.root

    @property
    def depot(self) -> Path:
        """Shared package sources, binary artifacts and precompile caches."""
        return self.root / "depot"

    @property
    def environments(self) -> Path:
        """Directory holding one subdirectory per resolved environment."""
        return self.root / "envs"

    @property
    def current(self) -> Path:
        """Link to the verified environment in use."""
        return self.root / "current"

    @property
    def current_bin(self) -> Path:
        """Link to the verified Julia binary matching ``current`` (for zero-overhead shell hints)."""
        return self.root / "current-bin"


@dataclass(frozen=True, slots=True)
class JuliaEnvironment:
    """A verified Julia environment, as recorded when it was built."""

    binary: str
    version: str
    project: Path
    depot: Path
    manifest_sha256: str
    packages: dict[str, str] = field(default_factory=dict)

    def process_env(self, base: Mapping[str, str]) -> dict[str, str]:
        """Child environment that sees only this project and the managed depot, and never downloads."""
        env = {key: value for key, value in base.items() if not key.startswith("JULIA")}
        env.update(JULIA_DEPOT_PATH=f"{self.depot}:", JULIA_LOAD_PATH="@:@stdlib", JULIA_PKG_OFFLINE="true",
                   JULIA_NUM_THREADS=str(max(1, min(4, os.cpu_count() or 1))))
        return env


def julia_paths(env: Mapping[str, str] | None = None) -> JuliaPaths:
    """Managed Julia locations below the platform state directory."""
    return JuliaPaths(plugin_state_dir("compute", env=env) / "julia")


def read_julia_environment(paths: JuliaPaths) -> JuliaEnvironment | None:
    """Load the environment ``current`` points to; ``None`` until one has been built and verified."""
    try:
        project = paths.current.resolve(strict=True)
        data: Any = json.loads((project / ENVIRONMENT_RECORD).read_text(encoding="utf-8"))
        binary, version = str(data["julia_bin"]), str(data["julia_version"])
        packages = {str(name): str(value) for name, value in dict(data["packages"]).items()}
        digest = str(data["manifest_sha256"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not os.access(binary, os.X_OK):
        return None
    return JuliaEnvironment(binary, version, project, paths.depot, digest, packages)


def lean_sandbox_dir(env: Mapping[str, str] | None = None) -> Path:
    """Shared Lean + Mathlib project used by the workspace, the shell hints and user projects."""
    return state_dir(env=env) / "workspace" / "lean-sandbox"


def find_octave_executable(configured: str | None = None, *, env: Mapping[str, str] | None = None) -> str | None:
    """Find ``octave-cli`` from an override or the Homebrew prefix."""
    source = os.environ if env is None else env
    for candidate in (configured, source.get("MP_COMPUTE_OCTAVE_BIN"), brew_prefix(env=source) / "bin/octave-cli"):
        if candidate and os.access(path := os.path.expanduser(os.fspath(candidate)), os.X_OK):
            return path
    return None


def homebrew_version(binary: str) -> str:
    """Version of a Homebrew formula read from its Cellar path, without running it."""
    parts = Path(os.path.realpath(binary)).parts
    if "Cellar" in parts and len(parts) > (index := parts.index("Cellar") + 2):
        return parts[index].partition("_")[0]
    return ""


__all__ = [
    "ENVIRONMENT_RECORD", "JuliaEnvironment", "JuliaPaths", "LEAN_TAG", "TOOLCHAIN_PREFIX", "find_octave_executable",
    "homebrew_version", "julia_paths", "lean_sandbox_dir", "lean_tag_key", "pinned_lean_tag", "read_julia_environment",
]
