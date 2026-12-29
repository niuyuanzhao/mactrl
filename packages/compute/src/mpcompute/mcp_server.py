"""Managed stdio MCP server (``compute`` / ``compute-mcp``) exposing deterministic math engines and ComputeLibrary."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from mpcompute.operations import COMPUTE_OPERATIONS
from mpcompute.service import ComputeService
from mpcompute.typed_text import ARGUED

SERVER_NAME: Final = "compute"
INSTRUCTIONS: Final = (
    "Deterministic mathematical compute, verification, and a library of saved, tested code across the unified "
    "installed engines: `compute_eval` (SymPy/NumPy/SciPy/mpmath/Matplotlib: symbolic algebra/calculus, separation of "
    "variables + dsolve, numerical PDEs via sparse FD/solve_ivp, linear algebra, stats, geometry, and translated "
    "Wolfram expressions), `compute_sage` (SageMath with FriCAS hard integrals, Singular Groebner bases, QEPCAD real "
    "quantifier elimination, Maxima fourier_elim/to_poly_solve, PARI, GAP, Normaliz, NetworkX, CVXOPT/CSDP), "
    "`compute_julia` (JuMP + HiGHS/Ipopt/Clarabel/SCS/SCIP/NLopt/Juniper/Pajarito/Alpine for LP/MILP/QP/conic/SDP/NLP/MINLP), "
    "`compute_octave` (MATLAB-compatible numerical scripts and stiff ODE cross-checks), and `lean_verify`/`lean_goal` "
    "(Lean 4 + Mathlib formal proofs). "
    "Engine pitfalls: (1) FriCAS `normalize` drops branch cuts (e.g. `atan(x)+atan(1/x)` -> `-pi/2` even for `x>0`, "
    "`acos(cos(x))` -> `x` unconditionally) — always verify on domain sample points; (2) Sage QEPCAD `solution='any-point'` "
    "errors on some curves — use QEPCAD for quantifier elimination only and get witnesses via SymPy/SCIP; (3) Maxima "
    "`fourier_elim`/`to_poly_solve` need `load(...)` first; (4) SymPy `parse_mathematica` leaves `D`/`Integrate`/`Table` "
    "unevaluated — rewrite directly to SymPy/Python; (5) Lean `polyrith` is retired — use local `linear_combination`, "
    "`nlinarith`, or `decide`; (6) SciPy 2nd-order Dirichlet spectral cross-checks need `dstn`/`idstn(type=1)`. "
    "Never blindly trust user math input: report inferred assumptions, domain/ambiguity diagnostics, and concrete "
    "counterexamples explicitly. Prefer searching and calling verified artifacts in ComputeLibrary over writing "
    "throwaway scripts. Report engine outputs faithfully and cite receipt_id for auditability; filing prose into "
    "any personal knowledge base is separate and remains the caller's responsibility."
)

_READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
_WRITE_ARTIFACT = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)


def create_compute_mcp_server(service: ComputeService) -> MCPServer:
    """Create the ``compute`` MCP SDK server wired to a ``ComputeService`` instance."""
    server = MCPServer(name=SERVER_NAME, instructions=INSTRUCTIONS)

    async def _run(op_name: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        result = await COMPUTE_OPERATIONS[op_name].invoke(service, payload, strict=False)
        # What a run does and does not show comes first: further down it is overlooked.
        for note in result.get("diagnostics") or ():
            said = f"{note.get('message')}\n{note.get('suggestion')}"
            if note.get("code") == ARGUED:  # neither its printed words nor a record to cite
                return {"ok": False, "agreement": result["agreement"], "error": said,
                        "typed": result["runs"][0]["details"]["typed"]}
            if note.get("code") in ("typed_text", "nothing_computed"):
                return {"evidence": said, **result}
        return result

    async def compute_status() -> dict[str, Any]:
        """Return available math engines (Python/SymPy/SciPy/mpmath, SageMath, FriCAS, Julia+JuMP, Octave, Lean 4) and library stats."""
        return await _run("status")

    async def compute_eval(
        code: str, inputs: dict[str, Any] | None = None, timeout_s: float = 20.0, save_plots: bool = True,
    ) -> dict[str, Any]:
        """Evaluate symbolic/numeric Python (SymPy, NumPy, SciPy, mpmath, matplotlib) in a clean isolated namespace.

        To check a derivation, compute every step: build both sides and print their difference, or evaluate the
        inequality over its whole range. Comments and printed wording check nothing: the result says which parts
        of the output were computed, and a script that mostly argues in prose is refused.
        """
        return await _run("eval", {"code": code, "inputs": inputs, "timeout_s": timeout_s, "save_plots": save_plots})

    async def compute_verify(
        lhs: str, rhs: str, relation: str = "==", assumptions: list[dict[str, Any]] | None = None,
        kind: str = "identity", variable: str = "", cross_check_sage: bool = False,
        sage_algorithm: str = "fricas", timeout_s: float = 25.0,
    ) -> dict[str, Any]:
        """Verify an equality, inequality, antiderivative, or ODE with assumption audit, counterexample probing, and optional Sage+FriCAS cross-check."""
        return await _run("verify", {
            "lhs": lhs, "rhs": rhs, "relation": relation, "assumptions": list(assumptions or ()),
            "kind": kind, "variable": variable, "cross_check_sage": cross_check_sage,
            "sage_algorithm": sage_algorithm, "timeout_s": timeout_s,
        })

    async def compute_matrix(matrix: list[list[str | int | float]], timeout_s: float = 20.0) -> dict[str, Any]:
        """Analyze a matrix with exact SymPy and numerical SciPy cross-checks (rank, det, trace, eigen, conditioning, inverse/pinv)."""
        return await _run("matrix", {"matrix": matrix, "timeout_s": timeout_s})

    async def compute_sage(
        code: str, preparse: bool = True, inputs: dict[str, Any] | None = None, timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Run isolated SageMath code (with Maxima, FriCAS, PARI, GAP, Singular) via the on-demand brew Sage worker."""
        return await _run("sage", {"code": code, "preparse": preparse, "inputs": inputs, "timeout_s": timeout_s})

    async def compute_julia(code: str, inputs: dict[str, Any] | None = None, timeout_s: float = 60.0) -> dict[str, Any]:
        """Run Julia with JuMP: LP, MILP, QP, conic, SDP, NLP and MINLP modelling, in a fresh module per call.

        `JuMP`, `HiGHS` and `LinearAlgebra` are loaded; load others with `using`: Ipopt (smooth NLP, local),
        Clarabel or SCS (conic, SDP), SCIP (global MINLP), NLopt (derivative-free), Juniper (heuristic MINLP),
        Pajarito (mixed-integer conic), Alpine (global polynomial). JuMP also reads .mps, .lp and .nl model files.
        Keep each model in a top-level variable, or return it: its termination status, objective, bound and gap
        are then reported in `runs[0].details.optimization`. LOCALLY_SOLVED is only a local optimum.
        """
        return await _run("julia", {"code": code, "inputs": inputs, "timeout_s": timeout_s})

    async def compute_octave(
        code: str, inputs: dict[str, Any] | None = None, timeout_s: float = 30.0, save_plots: bool = True,
    ) -> dict[str, Any]:
        """Run a GNU Octave (MATLAB-compatible) script in a fresh process; `inputs` is a struct, open figures are saved as PNG."""
        return await _run("octave", {"code": code, "inputs": inputs, "timeout_s": timeout_s, "save_plots": save_plots})

    async def lean_verify(code: str, goal: str = "", timeout_s: float = 150.0) -> dict[str, Any]:
        """Compile a Lean 4 snippet with two-pass anti-spoofing axiom auditing (only standard axioms are accepted)."""
        return await _run("lean_verify", {"code": code, "goal": goal, "timeout_s": timeout_s})

    async def lean_goal(code: str, line: int, character: int, timeout_s: float = 30.0) -> dict[str, Any]:
        """Inspect interactive Lean 4 LSP tactic goals and diagnostics at a 0-based (line, character) cursor position."""
        return await _run("lean_goal", {"code": code, "line": int(line), "character": int(character), "timeout_s": timeout_s})

    async def library_search(
        query: str = "", category: str = "", engine: str = "", tag: str = "", limit: int = 20,
    ) -> dict[str, Any]:
        """Search the saved code in ComputeLibrary."""
        return await _run("library_search", {"query": query, "category": category, "engine": engine, "tag": tag, "limit": int(limit)})

    async def library_call(artifact_id: str, inputs: dict[str, Any] | None = None, timeout_s: float = 30.0) -> dict[str, Any]:
        """Run saved code by ID with inputs and record an immutable receipt."""
        return await _run("library_call", {"artifact_id": artifact_id, "inputs": inputs, "timeout_s": timeout_s})

    async def library_register(
        artifact_id: str, title: str, code: str, category: str = "general", summary: str = "",
        math_spec: str = "", engine: str = "python", entrypoint: str = "run",
        assumptions: list[dict[str, Any]] | None = None, cases: list[dict[str, Any]] | None = None,
        lean_code: str = "", tags: list[str] | None = None, require_verified: bool = True,
        overwrite: bool = True, timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Save code for reuse after running and verifying all declared regression cases."""
        return await _run("library_register", {
            "artifact_id": artifact_id, "title": title, "category": category, "summary": summary,
            "math_spec": math_spec, "assumptions": list(assumptions or ()), "engine": engine, "code": code,
            "entrypoint": entrypoint, "lean_code": lean_code, "cases": list(cases or ()), "tags": list(tags or ()),
            "require_verified": require_verified, "overwrite": overwrite, "timeout_s": timeout_s,
        })

    async def library_verify(artifact_id: str = "", timeout_s: float = 30.0) -> dict[str, Any]:
        """Re-run regression cases on one artifact (or every artifact when artifact_id is empty) to confirm freshness."""
        return await _run("library_verify", {"artifact_id": artifact_id, "timeout_s": timeout_s})

    async def receipt_get(receipt_id: str) -> dict[str, Any]:
        """Retrieve an immutable computation receipt by receipt_id for verification or citation."""
        result = await _run("receipt_get", {"receipt_id": receipt_id})
        return result if result.get("ok") else {"ok": False, "error": f"Receipt not found: {receipt_id}"}

    for fn in (compute_status, compute_eval, compute_verify, compute_matrix, compute_sage,
               compute_julia, compute_octave, lean_verify, lean_goal, library_search, library_call, library_verify, receipt_get):
        server.add_tool(fn, name=fn.__name__, description=(fn.__doc__ or "").strip(), annotations=_READ_ONLY)
    server.add_tool(library_register, name="library_register", description=(library_register.__doc__ or "").strip(), annotations=_WRITE_ARTIFACT)
    return server


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the managed ``compute-mcp`` stdio MCP server."""
    parser = argparse.ArgumentParser(prog="compute-mcp")
    parser.add_argument("--root", type=Path, default=None, help="Override ComputeLibrary local state directory.")
    parser.add_argument("--lean-sandbox", type=Path, default=None, help="Override Lean 4 sandbox directory.")
    parser.add_argument("--lean-bin", type=str, default="lean", help="Lean 4 executable name or path.")
    parser.add_argument("--sage-bin", type=str, default=None, help="SageMath executable override.")
    parser.add_argument("--fricas-bin", type=str, default=None, help="FriCAS executable override.")
    args = parser.parse_args(argv)
    service = ComputeService(
        root=args.root,
        lean_sandbox=args.lean_sandbox,
        lean_executable=args.lean_bin,
        sage_bin=args.sage_bin,
        fricas_bin=args.fricas_bin,
    )
    try:
        create_compute_mcp_server(service).run("stdio")
    finally:
        service.close()
    return 0


__all__ = ["INSTRUCTIONS", "SERVER_NAME", "create_compute_mcp_server", "main"]
