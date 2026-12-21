"""Managed stdio MCP server (``compute`` / ``compute-mcp``) exposing deterministic math engines and ComputeLibrary."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from mpcompute.models import ArtifactCase, Assumption, ComputeArtifactSpec
from mpcompute.service import ComputeService

SERVER_NAME: Final = "compute"
INSTRUCTIONS: Final = (
    "Deterministic mathematical compute, verification, and GoSFAP executable artifact library "
    "(SymPy/NumPy/SciPy/mpmath, on-demand brew SageMath+FriCAS, and Lean 4 compilation + interactive LSP goals). "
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

    async def compute_status() -> dict[str, Any]:
        """Return available math engines (Python/SymPy/SciPy/mpmath, brew SageMath, FriCAS, Lean 4) and library stats."""
        return await asyncio.to_thread(service.status)

    async def compute_eval(
        code: str,
        inputs: dict[str, Any] | None = None,
        timeout_s: float = 20.0,
        save_plots: bool = True,
    ) -> dict[str, Any]:
        """Evaluate symbolic/numeric Python (SymPy, NumPy, SciPy, mpmath, matplotlib) in a clean isolated namespace."""
        res = await asyncio.to_thread(service.evaluate, code, inputs=inputs, timeout_s=timeout_s, save_plots=save_plots)
        return res.model_dump(mode="json")

    async def compute_verify(
        lhs: str,
        rhs: str,
        relation: str = "==",
        assumptions: list[dict[str, Any]] | None = None,
        kind: str = "identity",
        variable: str = "",
        cross_check_sage: bool = False,
        sage_algorithm: str = "fricas",
        timeout_s: float = 25.0,
    ) -> dict[str, Any]:
        """Verify an equality, inequality, antiderivative, or ODE with assumption audit, counterexample probing, and optional Sage+FriCAS cross-check."""
        parsed = [Assumption.model_validate(item) for item in (assumptions or [])]
        res = await asyncio.to_thread(
            service.verify_claim,
            lhs,
            rhs,
            relation=relation,
            assumptions=parsed,
            kind=kind,
            variable=variable,
            cross_check_sage=cross_check_sage,
            sage_algorithm=sage_algorithm,
            timeout_s=timeout_s,
        )
        return res.model_dump(mode="json")

    async def compute_matrix(
        matrix: list[list[str | int | float]],
        timeout_s: float = 20.0,
    ) -> dict[str, Any]:
        """Analyze a matrix with exact SymPy and numerical SciPy cross-checks (rank, det, trace, eigen, conditioning, inverse/pinv)."""
        res = await asyncio.to_thread(service.analyze_matrix, matrix, timeout_s=timeout_s)
        return res.model_dump(mode="json")

    async def compute_sage(
        code: str,
        preparse: bool = True,
        inputs: dict[str, Any] | None = None,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Run isolated SageMath code (with Maxima, FriCAS, PARI, GAP, Singular) via the on-demand brew Sage worker."""
        res = await asyncio.to_thread(service.run_sage, code, preparse=preparse, inputs=inputs, timeout_s=timeout_s)
        return res.model_dump(mode="json")

    async def lean_verify(
        code: str,
        goal: str = "",
        timeout_s: float = 150.0,
    ) -> dict[str, Any]:
        """Compile a Lean 4 snippet with two-pass anti-spoofing axiom auditing (only standard axioms are accepted)."""
        return await asyncio.to_thread(service.lean_verify, code, goal=goal, timeout_s=timeout_s)

    async def lean_goal(
        code: str,
        line: int,
        character: int,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Inspect interactive Lean 4 LSP tactic goals and diagnostics at a 0-based (line, character) cursor position."""
        return await asyncio.to_thread(service.lean_goal, code, line=int(line), character=int(character), timeout_s=timeout_s)

    async def library_search(
        query: str = "",
        category: str = "",
        engine: str = "",
        tag: str = "",
        limit: int = 20,
    ) -> dict[str, Any]:
        """Search GoSFAP executable mathematical artifacts in ComputeLibrary."""
        return await asyncio.to_thread(service.library_search, query, category=category, engine=engine, tag=tag, limit=int(limit))

    async def library_call(
        artifact_id: str,
        inputs: dict[str, Any] | None = None,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Execute a registered GoSFAP artifact by ID with inputs and record an immutable receipt."""
        res = await asyncio.to_thread(service.library_call, artifact_id, inputs=inputs, timeout_s=timeout_s)
        return res.model_dump(mode="json")

    async def library_register(
        artifact_id: str,
        title: str,
        code: str,
        category: str = "general",
        summary: str = "",
        math_spec: str = "",
        engine: str = "python",
        entrypoint: str = "run",
        assumptions: list[dict[str, Any]] | None = None,
        cases: list[dict[str, Any]] | None = None,
        lean_code: str = "",
        tags: list[str] | None = None,
        require_verified: bool = True,
        overwrite: bool = True,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Register an executable GoSFAP artifact after running and verifying all declared regression cases."""
        spec = ComputeArtifactSpec(
            id=artifact_id,
            title=title,
            category=category,
            summary=summary,
            math_spec=math_spec,
            assumptions=[Assumption.model_validate(item) for item in (assumptions or [])],
            engine=engine,  # type: ignore[arg-type]
            code=code,
            entrypoint=entrypoint,
            lean_code=lean_code,
            cases=[ArtifactCase.model_validate(item) for item in (cases or [])],
            tags=list(tags or []),
        )
        return await asyncio.to_thread(
            service.library_register,
            spec,
            run_cases=True,
            require_verified=require_verified,
            overwrite=overwrite,
            timeout_s=timeout_s,
        )

    async def library_verify(artifact_id: str = "", timeout_s: float = 30.0) -> dict[str, Any]:
        """Re-run regression cases on one artifact (or every artifact when artifact_id is empty) to confirm freshness."""
        return await asyncio.to_thread(service.library_verify, artifact_id=artifact_id, timeout_s=timeout_s)

    async def receipt_get(receipt_id: str) -> dict[str, Any]:
        """Retrieve an immutable computation receipt by receipt_id for verification or citation."""
        record = await asyncio.to_thread(service.get_receipt, receipt_id)
        if record is None:
            return {"ok": False, "error": f"Receipt not found: {receipt_id}"}
        return {"ok": True, "receipt": record.model_dump(mode="json")}

    read_only_tools = (
        ("compute_status", compute_status),
        ("compute_eval", compute_eval),
        ("compute_verify", compute_verify),
        ("compute_matrix", compute_matrix),
        ("compute_sage", compute_sage),
        ("lean_verify", lean_verify),
        ("lean_goal", lean_goal),
        ("library_search", library_search),
        ("library_call", library_call),
        ("library_verify", library_verify),
        ("receipt_get", receipt_get),
    )
    for name, fn in read_only_tools:
        server.add_tool(fn, name=name, description=(fn.__doc__ or "").strip(), annotations=_READ_ONLY)
    server.add_tool(
        library_register,
        name="library_register",
        description=(library_register.__doc__ or "").strip(),
        annotations=_WRITE_ARTIFACT,
    )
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
