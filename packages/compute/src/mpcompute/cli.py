"""``compute-ctl``: inspect status and run declarative upgrades for the shared compute engines."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import os
import shutil
import sys
from typing import Any

from mpcore.paths import brew_prefix

from .julia_engine import JuliaComputeWorker
from .lean import LeanSnippetVerifier
from .octave_engine import OctaveComputeWorker
from .provision import run_julia_smoke, sync_all_toolchains, sync_julia, sync_lean
from .sage_engine import SageComputeWorker
from .toolchains import homebrew_version, julia_paths, lean_sandbox_dir, read_julia_environment


def collect_status(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Passive status snapshot across all compute toolchains (spawns no engine subprocess)."""
    import mpmath
    import numpy
    import scipy
    import sympy

    source = os.environ if env is None else env
    sage = SageComputeWorker(env=source).status()
    julia = JuliaComputeWorker(env=source).status()
    octave = OctaveComputeWorker(env=source).status()
    lean = LeanSnippetVerifier(lean_sandbox_dir(env=source)).status(probe=False)
    mzn = str(brew_prefix(env=source) / "bin" / "minizinc")
    if not os.access(mzn, os.X_OK):
        mzn = shutil.which("minizinc", path=source.get("PATH", os.defpath)) or ""
    return {
        "ok": True,
        "python": {
            "available": True,
            "sympy": sympy.__version__,
            "numpy": numpy.__version__,
            "scipy": scipy.__version__,
            "mpmath": mpmath.__version__,
        },
        "sage": sage,
        "julia": julia,
        "octave": octave,
        "minizinc": {
            "available": bool(mzn),
            "binary": mzn,
            "version": homebrew_version(mzn) if mzn else "",
        },
        "lean": lean,
    }


def _emit(payload: dict[str, Any], *, as_json: bool) -> int:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        msg = payload.get("message") or payload.get("status") or ("ok" if payload.get("ok") else "failed")
        print(msg)
        for act in payload.get("actions") or ():
            print(f"  + {act}")
        for warn in payload.get("warnings") or ():
            print(f"  ! {warn}", file=sys.stderr)
    return int(payload.get("exit_code", 0 if payload.get("status") != "failed" and payload.get("ok", True) else 1))


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for ``compute-ctl``."""
    parser = argparse.ArgumentParser(prog="compute-ctl", description="Manage shared compute toolchains.")
    sub = parser.add_subparsers(dest="cmd")

    p_status = sub.add_parser("status", help="Show status of all compute engines without spawning them.")
    p_status.add_argument("--json", action="store_true", dest="as_json")

    p_sync = sub.add_parser("sync", help="Provision and auto-bump managed Julia and Lean toolchains.")
    p_sync.add_argument("--dry-run", action="store_true")
    p_sync.add_argument("--json", action="store_true", dest="as_json")
    p_sync.add_argument("--offline", action="store_true")
    p_sync.add_argument("--julia-only", action="store_true")
    p_sync.add_argument("--lean-only", action="store_true")

    p_julia = sub.add_parser("julia", help="Manage the shared Julia + JuMP environment.")
    p_julia.add_argument("action", nargs="?", default="status", choices=["status", "sync", "smoke"])
    p_julia.add_argument("--dry-run", action="store_true")
    p_julia.add_argument("--offline", action="store_true")
    p_julia.add_argument("--json", action="store_true", dest="as_json")

    p_lean = sub.add_parser("lean", help="Manage the shared Lean 4 + Mathlib sandbox.")
    p_lean.add_argument("action", nargs="?", default="status", choices=["status", "sync"])
    p_lean.add_argument("--dry-run", action="store_true")
    p_lean.add_argument("--offline", action="store_true")
    p_lean.add_argument("--json", action="store_true", dest="as_json")

    args = parser.parse_args(argv)
    if args.cmd in (None, "status"):
        data = collect_status()
        if getattr(args, "as_json", False):
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        py = data["python"]
        print(f"Python:   SymPy {py['sympy']}, SciPy {py['scipy']}, NumPy {py['numpy']}, mpmath {py['mpmath']}")
        sg = data["sage"]
        print(f"Sage:     {'ok' if sg['available'] else 'missing'} {sg.get('version', '')} (FriCAS {'ok' if sg['fricas_available'] else 'missing'} {sg.get('fricas_version', '')})")
        jl = data["julia"]
        print(f"Julia:    {'ready' if jl['provisioned'] else ('installed/unprovisioned' if jl['available'] else 'missing')} {jl['version']} ({len(jl['packages'])} packages)")
        oc = data["octave"]
        print(f"Octave:   {'ok' if oc['available'] else 'missing'} {oc['version']}")
        mz = data["minizinc"]
        print(f"MiniZinc: {'ok' if mz['available'] else 'missing'} {mz['version']}")
        ln = data["lean"]
        print(f"Lean:     {'ok' if ln['available'] else 'missing'} (mathlib={'yes' if ln['has_mathlib'] else 'no'}, sandbox={ln['sandbox_dir']})")
        return 0

    if args.cmd == "sync":
        res = sync_all_toolchains(
            dry_run=args.dry_run,
            offline=args.offline,
            julia_only=args.julia_only,
            lean_only=args.lean_only,
        )
        return _emit(res, as_json=args.as_json)

    if args.cmd == "julia":
        if args.action == "status":
            data = JuliaComputeWorker().status()
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        if args.action == "sync":
            return _emit(sync_julia(dry_run=args.dry_run, offline=args.offline), as_json=args.as_json)
        resolved = read_julia_environment(julia_paths())
        if resolved is None:
            print("Managed Julia environment is not provisioned.", file=sys.stderr)
            return 1
        ok, results, tail = run_julia_smoke(resolved)
        if args.as_json:
            print(json.dumps({"ok": ok, "results": results}, ensure_ascii=False, indent=2))
        else:
            for k, v in sorted(results.items()):
                print(f"{'PASS' if not v else 'FAIL'} {k}{(': ' + v) if v else ''}")
            if not results:
                print(tail, file=sys.stderr)
        return 0 if ok else 1

    if args.cmd == "lean":
        sb = lean_sandbox_dir()
        if args.action == "status":
            print(json.dumps(LeanSnippetVerifier(sb).status(probe=False), ensure_ascii=False, indent=2))
            return 0
        res = sync_lean(sandbox=sb, dry_run=args.dry_run, offline=args.offline)
        return _emit(res, as_json=args.as_json)

    return 2


__all__ = ["collect_status", "main"]
