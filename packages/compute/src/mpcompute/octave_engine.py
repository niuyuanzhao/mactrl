"""GNU Octave execution: one fresh process per script, so nothing carries over between calls."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from typing import Any

from mpcore.process import ProcessResult, run_argv

from .jobs import ProcessActivity
from .models import EngineRun
from .toolchains import find_octave_executable, homebrew_version

RunnerFn = Callable[..., ProcessResult]
_MAX_STDOUT = 262_144
_MAX_RESULT = 20_000
# octave-cli starts faster but cannot render figures; the Qt build is used only for scripts that draw.
_DRAWS = re.compile(
    r"\b(?:figure|plot3?|plotyy|semilog[xy]|loglog|errorbar|scatter3?|bar3?|barh|hist|histogram|stairs|stem3?|area|pie3?"
    r"|surf[cl]?|mesh[cz]?|contour[f3]?|quiver3?|pcolor|imagesc|image|imshow|ezplot|fplot|polar|fill3?|patch|line|print)\b")

_DRIVER = """\
function mp_compute_main (dir)
  reply = struct ("ok", false, "result", "", "error", "");
  try
    [value, found] = mp_compute_job (fullfile (dir, "inputs.json"), fullfile (dir, "job.m"));
    if (found)
      reply.result = mp_compute_text (value);
      if (mp_compute_encodable (value))
        reply.value = value;
      end
    end
    figures = [];
    if (isfolder (fullfile (dir, "plots")))
      figures = sort (double (findall (0, "type", "figure")));
    end
    for k = 1:numel (figures)
      print (figures(k), "-dpng", "-r150", fullfile (dir, "plots", sprintf ("%d.png", k)));
    end
    reply.ok = true;
  catch err
    reply.error = err.message;
    at = find (strcmp ({err.stack.name}, "job"), 1);
    if (! isempty (at))
      reply.error = sprintf ("%s (line %d)", err.message, err.stack(at).line);
    end
  end
  fid = fopen (fullfile (dir, "reply.json"), "w");
  fputs (fid, jsonencode (reply));
  fclose (fid);
end

% jsonencode drops imaginary parts and turns NaN and Inf into null.
function ok = mp_compute_encodable (value)
  if (isnumeric (value))
    ok = isreal (value) && all (isfinite (value(:)));
  elseif (iscell (value))
    ok = all (cellfun (@mp_compute_encodable, value(:)));
  elseif (isstruct (value))
    ok = mp_compute_encodable (struct2cell (value));
  else
    ok = ischar (value) || islogical (value);
  end
end

function text = mp_compute_text (value)
  if (ischar (value) && rows (value) <= 1)
    text = value;
  elseif ((isnumeric (value) || islogical (value)) && ndims (value) == 2 && numel (value) <= 100)
    text = mat2str (value, 15);
  else
    text = strtrim (evalc ("disp (value)"));
  end
end

% The script runs in this function's own scope, which holds only `inputs`.
function [value, found] = mp_compute_job (varargin)
  inputs = jsondecode (fileread (varargin{1}));
  run (varargin{2});
  value = []; found = true;
  if (exist ("result", "var"))
    value = result;
  elseif (exist ("ans", "var"))
    value = ans;
  else
    found = false;
  end
end
"""


def _keep_plots(source: Path, artifact_dir: Path) -> list[str]:
    saved = []
    for plot in sorted(source.glob("*.png"), key=lambda path: int(path.stem)):
        artifact_dir.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="octave-", suffix=".png", dir=artifact_dir)
        os.close(fd)
        shutil.copyfile(plot, name)
        saved.append(name)
    return saved


class OctaveComputeWorker:
    """Run trusted Octave scripts; keeps no process between calls."""

    def __init__(self, octave_bin: str | None = None, *, env: Mapping[str, str] | None = None,
                 runner: RunnerFn = run_argv) -> None:
        self._octave_bin = octave_bin
        self._env = dict(os.environ if env is None else env)
        self._runner = runner
        self._activity = ProcessActivity()

    def close(self) -> None:
        """Nothing to release: every call owns its process."""

    def runtime_status(self) -> dict[str, Any]:
        """Report the active Octave processes without probing executable availability."""
        return self._activity.status()

    def status(self) -> dict[str, Any]:
        """Report the installed Octave and its version without starting it."""
        binary = find_octave_executable(self._octave_bin, env=self._env)
        return {"available": binary is not None, "binary": binary or "",
                "version": homebrew_version(binary) if binary else "", **self.runtime_status()}

    def eval_octave(self, code: str, *, inputs: Mapping[str, Any] | None = None, timeout_s: float | None = None,
                    artifact_dir: Path | None = None) -> EngineRun:
        """Run a script with ``inputs`` as a struct; its value is ``result``, or the last expression."""
        binary = find_octave_executable(self._octave_bin, env=self._env)
        if binary is None:
            return EngineRun(engine="octave", ok=False, error="GNU Octave is not installed (Homebrew formula `octave`).")
        started = time.monotonic()
        run = EngineRun(engine="octave", engine_version=homebrew_version(binary), ok=False)
        env, argv = dict(self._env), [binary]
        full = str(Path(binary).with_name("octave"))
        if artifact_dir is not None and _DRAWS.search(code) and os.access(full, os.X_OK):
            argv = [full, "--no-gui"]
            env["QT_MAC_DISABLE_FOREGROUND_APPLICATION_TRANSFORM"] = "1"  # no Dock icon, no focus change
        with tempfile.TemporaryDirectory(prefix="mactrl-octave-") as name:
            work = Path(os.path.realpath(name))
            if artifact_dir is not None:
                (work / "plots").mkdir()
            try:
                (work / "inputs.json").write_text(json.dumps(dict(inputs or {}), allow_nan=False), encoding="utf-8")
            except (TypeError, ValueError) as exc:
                return run.model_copy(update={"error": f"Invalid inputs: {exc}"})
            (work / "job.m").write_text(code + "\n", encoding="utf-8")
            (work / "mp_compute_main.m").write_text(_DRIVER, encoding="utf-8")
            start = 'set (0, "defaultfigurevisible", "off"); mp_compute_main (pwd ());'
            try:
                proc = self._activity.run(self._runner, [*argv, "--no-init-file", "--no-history", "--quiet", "--eval", start],
                                    timeout=timeout_s, cwd=work, env=env, max_output_bytes=4 * _MAX_STDOUT)
            except OSError as exc:
                return run.model_copy(update={"error": f"Could not start Octave: {exc}"})
            run.elapsed_ms = int((time.monotonic() - started) * 1000)
            stdout = proc.stdout.decode("utf-8", errors="replace")
            run.stdout = stdout[:_MAX_STDOUT]
            if len(stdout) > _MAX_STDOUT:
                run.details["stdout_truncated"] = True
            if proc.canceled:
                return run.model_copy(update={"error": "Octave execution canceled."})
            if proc.timed_out:
                run.error = f"Octave timed out after {timeout_s:g}s."
                return run
            try:
                reply = json.loads((work / "reply.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                run.error = proc.stderr.decode("utf-8", errors="replace").strip()[-4000:] or f"Octave exited with {proc.returncode}."
                return run
            run.ok = reply["ok"] is True
            run.result = str(reply["result"])[:_MAX_RESULT]
            run.error = str(reply["error"]).replace(f"{work}/", "").strip()[:4000]
            if "value" in reply:
                run.details["value"] = reply["value"]
            if artifact_dir is not None and (saved := _keep_plots(work / "plots", artifact_dir)):
                run.details["artifacts"] = saved
            return run


__all__ = ["OctaveComputeWorker"]
