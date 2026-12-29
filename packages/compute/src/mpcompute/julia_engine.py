"""Lazy resident Julia + JuMP worker backed by the single managed Julia environment."""

from __future__ import annotations

from collections.abc import Mapping
from importlib import resources
import os
from pathlib import Path
import shutil
from typing import Any

from mpcore.paths import brew_prefix

from .models import EngineRun
from .python_engine import _JsonLineWorker
from .toolchains import JuliaPaths, julia_paths, read_julia_environment


def _worker_script() -> str:
    return str(resources.files("mpcompute").joinpath("assets/julia/worker.jl"))


class JuliaComputeWorker(_JsonLineWorker):
    """Run trusted Julia and JuMP code in one lazy resident process per environment generation."""

    def __init__(
        self,
        root: Path | str | None = None,
        *,
        idle_timeout_s: float = 600.0,
        env: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__("julia", idle_timeout_s)
        self._env = dict(os.environ if env is None else env)
        self._paths = JuliaPaths(Path(root).expanduser()) if root is not None else julia_paths(env=self._env)

    @property
    def paths(self) -> JuliaPaths:
        """Return the managed Julia layout used by this worker."""
        return self._paths

    def status(self) -> dict[str, Any]:
        """Report managed Julia availability and package versions without starting Julia."""
        resolved = read_julia_environment(self._paths)
        launcher = self._find_launcher()
        running = self.is_running()
        if resolved is None:
            return {
                "available": launcher is not None,
                "provisioned": False,
                "binary": launcher or "",
                "version": "",
                "project_dir": "",
                "depot_dir": str(self._paths.depot),
                "packages": {},
                "running": running,
            }
        return {
            "available": True,
            "provisioned": True,
            "binary": resolved.binary,
            "version": resolved.version,
            "project_dir": str(resolved.project),
            "depot_dir": str(resolved.depot),
            "packages": dict(resolved.packages),
            "running": running,
        }

    def _find_launcher(self) -> str | None:
        for candidate in (
            self._env.get("MP_COMPUTE_JULIA_BIN"),
            str(brew_prefix(env=self._env) / "bin" / "juliaup"),
            shutil.which("juliaup", path=self._env.get("PATH", os.defpath)),
            shutil.which("julia", path=self._env.get("PATH", os.defpath)),
        ):
            if candidate and os.access(candidate, os.X_OK):
                return str(Path(candidate).absolute())
        return None

    def eval_julia(
        self,
        code: str,
        *,
        inputs: Mapping[str, Any] | None = None,
        timeout_s: float = 60.0,
    ) -> EngineRun:
        """Evaluate trusted Julia/JuMP code inside a fresh temporary module."""
        resolved = read_julia_environment(self._paths)
        if resolved is None:
            return EngineRun(
                engine="julia",
                ok=False,
                error="Managed Julia + JuMP environment is not provisioned; run `compute-ctl sync` first.",
            )
        worker = _worker_script()
        argv = [
            resolved.binary,
            "--startup-file=no",
            f"--project={resolved.project}",
            worker,
        ]
        child_env = resolved.process_env(self._env)
        key = (resolved.binary, resolved.version, str(resolved.project), resolved.manifest_sha256, worker)
        return self._request(
            argv,
            {"code": code, "inputs": dict(inputs or {})},
            timeout_s=timeout_s,
            env=child_env,
            key=key,
        )


__all__ = ["JuliaComputeWorker"]
