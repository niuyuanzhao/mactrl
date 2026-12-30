"""Lazy resident Julia + JuMP worker backed by the single managed Julia environment."""

from __future__ import annotations

import codecs
from collections.abc import Mapping
from importlib import resources
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any

from mpcore.paths import brew_prefix

from .jobs import current_job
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
        runtime = self.runtime_status()
        if resolved is None:
            return {
                "available": launcher is not None,
                "provisioned": False,
                "binary": launcher or "",
                "version": "",
                "project_dir": "",
                "depot_dir": str(self._paths.depot),
                "packages": {},
                **runtime,
            }
        return {
            "available": True,
            "provisioned": True,
            "binary": resolved.binary,
            "version": resolved.version,
            "project_dir": str(resolved.project),
            "depot_dir": str(resolved.depot),
            "packages": dict(resolved.packages),
            **runtime,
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
        timeout_s: float | None = None,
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
        request = {"code": code, "inputs": dict(inputs or {})}
        if (job := current_job.get()) is None:
            return self._request(argv, request, timeout_s=timeout_s, env=child_env, key=key)
        with tempfile.TemporaryDirectory(prefix="mactrl-julia-") as tmp:
            log = Path(tmp) / "solver.log"
            log.touch(mode=0o600)
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            with log.open("rb", buffering=0) as stream:
                def tail() -> None:
                    if text := decoder.decode(stream.read(65536)):
                        job.on_output(text)

                return self._request(argv, {**request, "log_path": str(log)}, timeout_s=timeout_s,
                                     env=child_env, key=key, on_poll=tail)


__all__ = ["JuliaComputeWorker"]
