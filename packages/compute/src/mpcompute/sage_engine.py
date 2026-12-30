"""Lazy SageMath execution and FriCAS integral cross-checks."""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mpcore.paths import brew_prefix

from .models import EngineRun
from .python_engine import _EVAL_SCRIPT, _JsonLineWorker
from .toolchains import homebrew_version


def _executable(candidate: str | Path | None, env: Mapping[str, str]) -> str | None:
    if not candidate:
        return None
    name = os.fspath(candidate)
    if name.startswith("~/") and env.get("HOME"):
        name = str(Path(env["HOME"]) / name[2:])
    path = shutil.which(str(Path(name).expanduser()), path=env.get("PATH", os.defpath))
    return str(Path(path).absolute()) if path else None


def _cask_version(path: Path) -> tuple[tuple[int, ...], str]:
    return tuple(map(int, re.findall(r"\d+", path.name))), path.name


def find_sage_executable(configured: str | None = None, *, env: Mapping[str, str] | None = None) -> str | None:
    """Find an executable Sage launcher, preferring explicit and PATH overrides."""
    source = os.environ if env is None else env
    for candidate in (configured, source.get("MP_COMPUTE_SAGE_BIN"), "sage"):
        if path := _executable(candidate, source):
            return path
    for app in sorted(Path("/Applications").glob("SageMath-*.app"), key=_cask_version, reverse=True):
        launcher = app / "Contents/Frameworks/Sage.framework/Versions/Current/local/bin/sage"
        if path := _executable(launcher, source):
            return path
    return None


def find_fricas_executable(configured: str | None = None, *, env: Mapping[str, str] | None = None) -> str | None:
    """Find an executable FriCAS launcher in configuration, PATH, or Homebrew."""
    source = os.environ if env is None else env
    for candidate in (configured, "fricas", brew_prefix(env=source) / "bin/fricas"):
        if path := _executable(candidate, source):
            return path
    return None


_SAGE_WORKER_SCRIPT = _EVAL_SCRIPT + '''
import sage.all as sage
from sage.features import Executable
from sage.interfaces.fricas import fricas
from sage.repl.preparse import preparse
from sage.version import version

if sys.argv[1]:
    fricas.set_server_and_command(command=[Executable("fricas", executable=sys.argv[1]), "-nosman"])
base_ns = {name: value for name, value in vars(sage).items() if not name.startswith("_")}
base_ns.update(x=sage.SR.var("x"), sage=sage)


def dispatch(request):
    try:
        if request["operation"] == "integral":
            value = sage.integrate(sage.SR(request["expr"]), sage.SR.var(request["var"]),
                                   algorithm=request["algorithm"])
        else:
            ns = dict(base_ns)
            ns["inputs"] = request.get("inputs") or {}
            code = request["code"]
            value = evaluate_code(preparse(code) if request["preparse"] else code, ns)
        return dict(result=repr(value), latex=str(sage.latex(value)) if value is not None else "")
    finally:
        # Sage's PTY creates a separate process group for FriCAS. Release it
        # after each request; loss of Sage closes the PTY on a hard timeout.
        if fricas.is_running():
            fricas.quit()


run_worker(dispatch, version)
'''


def _sage_version_from_path(binary: str | None) -> str:
    if not binary:
        return ""
    match = re.search(r"SageMath-([0-9]+(?:-[0-9]+)*)\.app", binary)
    if match:
        return match.group(1).replace("-", ".")
    return homebrew_version(binary)


class SageComputeWorker(_JsonLineWorker):
    """Run trusted Sage code on demand, outside the managed Python installation."""

    def __init__(self, sage_bin: str | None = None, *, fricas_bin: str | None = None,
                 idle_timeout_s: float = 600.0, env: Mapping[str, str] | None = None):
        super().__init__("sage", idle_timeout_s)
        self._sage_bin = sage_bin
        self._fricas_bin = fricas_bin
        self._env = dict(os.environ if env is None else env)

    def status(self) -> dict[str, Any]:
        """Report executable availability and current liveness without starting Sage."""
        binary = find_sage_executable(self._sage_bin, env=self._env)
        fricas = find_fricas_executable(self._fricas_bin, env=self._env)
        runtime = self.runtime_status()
        return dict(
            available=binary is not None,
            binary=binary,
            version=_sage_version_from_path(binary),
            fricas_available=fricas is not None,
            fricas_binary=fricas,
            fricas_version=homebrew_version(fricas) if fricas else "",
            **runtime,
        )

    def _sage_request(self, request: Mapping[str, Any], timeout_s: float | None) -> EngineRun:
        binary = find_sage_executable(self._sage_bin, env=self._env)
        if binary is None:
            return EngineRun(engine="sage", ok=False, error="SageMath executable not found; install the SageMath Homebrew cask.")
        fricas = find_fricas_executable(self._fricas_bin, env=self._env)
        if request.get("algorithm") == "fricas" and fricas is None:
            return EngineRun(engine="sage", ok=False, error="FriCAS executable not found; install the fricas Homebrew formula.")
        env = self._env.copy()
        env.pop("PYTHONPATH", None)
        env.pop("PYTHONHOME", None)
        env["PYTHONNOUSERSITE"] = "1"
        env["PATH"] = os.pathsep.join((str(brew_prefix(env=env) / "bin"), env.get("PATH", os.defpath)))
        argv = [binary, "-python", "-u", "-c", _SAGE_WORKER_SCRIPT, fricas or ""]
        return self._request(argv, request, timeout_s=timeout_s, env=env)

    def eval_sage(self, code: str, *, preparse: bool = True, inputs: Mapping[str, Any] | None = None,
                  timeout_s: float | None = None) -> EngineRun:
        """Evaluate trusted Sage code with fresh globals and optional preparsing."""
        return self._sage_request(dict(operation="eval", code=code, preparse=preparse, inputs=dict(inputs or {})), timeout_s)

    def cross_check_integral(self, expr: str, var: str = "x", *, algorithm: str = "fricas",
                             timeout_s: float | None = None) -> EngineRun:
        """Integrate a symbolic expression with Sage's selected integration algorithm."""
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", var):
            return EngineRun(engine="sage", ok=False, error="Expected a valid independent variable name.")
        # Parse the expression in Sage's symbolic ring; do not interpolate it into code.
        return self._sage_request(dict(operation="integral", expr=expr, var=var, algorithm=algorithm), timeout_s)


__all__ = ["SageComputeWorker", "find_fricas_executable", "find_sage_executable"]
