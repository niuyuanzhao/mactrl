"""End-to-end integration tests for ComputeService and the managed ``compute`` MCP server."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from mpcompute.lean import find_lean_executable
from mpcompute.mcp_server import create_compute_mcp_server
from mpcompute.models import ArtifactCase, Assumption, ComputeArtifactSpec
from mpcompute.sage_engine import find_fricas_executable, find_sage_executable
from mpcompute.service import ComputeService


def test_service_eval_verify_matrix_library_and_receipts(tmp_path: Path) -> None:
    svc = ComputeService(root=tmp_path / "compute-state")
    try:
        st = svc.status()
        assert st["ok"] is True
        assert st["python"]["available"] is True
        assert st["library"]["artifact_count"] == 0

        # 1. Evaluate Python symbolic expression + verify receipt persistence.
        ev2 = svc.evaluate("x = sp.Symbol('x'); result = sp.integrate(x**2 * sp.sin(x), x)")
        assert ev2.ok is True, ev2
        assert ev2.receipt_id.startswith("rcpt_")
        rcpt = svc.library.get_receipt(ev2.receipt_id)
        assert rcpt is not None and rcpt.result.receipt_id == ev2.receipt_id

        # 2. Input-health & counterexample refutation: matrix exponential non-commutativity.
        bad_exp = svc.verify_claim("exp(A + B)", "exp(A) * exp(B)")
        assert bad_exp.agreement == "refuted", bad_exp
        assert bad_exp.counterexamples, bad_exp
        assert any(d.code == "noncommutative_ambiguity" for d in bad_exp.diagnostics), bad_exp.diagnostics

        # 3. Matrix analysis with exact + SciPy numeric cross-check.
        mat = svc.analyze_matrix([[1, 2], [2, 1]])
        assert mat.ok is True and mat.agreement == "agreed", mat
        assert mat.receipt_id.startswith("rcpt_")

        # 4. saved-code artifact library: broken case rejected when require_verified=True!
        bad_spec = ComputeArtifactSpec(
            id="bad-sum-sq",
            title="Wrong Sum of Squares",
            category="combinatorics",
            math_spec="sum_{k=1}^n k^2",
            engine="python",
            code="def run(n):\n    return n * (n + 1) * (2 * n + 1) // 2\n",
            cases=[ArtifactCase(inputs={"n": 3}, expected=14)],
        )
        rejected = svc.library_register(bad_spec, require_verified=True)
        assert rejected["ok"] is False and rejected["registered"] is False
        assert svc.library.get_artifact("bad-sum-sq") is None

        # 5. Valid saved-code artifact registers, passes regression cases, searches, calls, and re-verifies!
        good_spec = ComputeArtifactSpec(
            id="sum-squares-exact",
            title="Exact Sum of Squares",
            category="combinatorics",
            summary="Closed-form exact integer sum of first n squares.",
            math_spec="sum_{k=1}^n k^2 = n(n+1)(2n+1)/6",
            assumptions=[Assumption(name="n", domain="natural")],
            engine="python",
            code="def run(n):\n    return int(n) * (int(n) + 1) * (2 * int(n) + 1) // 6\n",
            cases=[
                ArtifactCase(inputs={"n": 1}, expected=1),
                ArtifactCase(inputs={"n": 3}, expected=14),
                ArtifactCase(inputs={"n": 10}, expected=385),
            ],
            tags=["series", "exact"],
        )
        reg = svc.library_register(good_spec, require_verified=True)
        assert reg["ok"] is True and reg["registered"] is True, reg
        assert reg["verification"]["passed"] is True

        found = svc.library_search("squares", category="combinatorics")
        assert found["count"] == 1 and found["artifacts"][0]["id"] == "sum-squares-exact"

        called = svc.library_call("sum-squares-exact", inputs={"n": 5})
        assert called.ok is True and called.normalized == "55"
        assert called.receipt_id.startswith("rcpt_")
        call_rcpt = svc.library.get_receipt(called.receipt_id)
        assert call_rcpt is not None and call_rcpt.artifact_id == "sum-squares-exact"

        recheck = svc.library_verify("sum-squares-exact")
        assert recheck["ok"] is True and recheck["checked"] == 1
    finally:
        svc.close()


def test_compute_mcp_server_tools_end_to_end(tmp_path: Path) -> None:
    svc = ComputeService(root=tmp_path / "mcp-state")
    server = create_compute_mcp_server(svc)
    try:
        async def exercise() -> None:
            tools = await server.list_tools()
            names = sorted(t.name for t in tools)
            assert names == sorted([
                "compute_status",
                "compute_eval",
                "compute_verify",
                "compute_matrix",
                "compute_sage",
                "compute_julia",
                "compute_octave",
                "lean_verify",
                "lean_goal",
                "library_search",
                "library_call",
                "library_register",
                "library_verify",
                "receipt_get",
                "compute_job_wait",
                "compute_job_status",
                "compute_jobs",
                "compute_job_cancel",
            ])

            status_res = (await server.call_tool("compute_status", {})).structured_content
            assert status_res["ok"] is True

            verify_res = (await server.call_tool(
                "compute_verify",
                {"lhs": "sqrt(x**2)", "rhs": "x"},
            )).structured_content
            assert verify_res["agreement"] == "refuted", verify_res
            assert verify_res["receipt_id"].startswith("rcpt_")

            rcpt_res = (await server.call_tool("receipt_get", {"receipt_id": verify_res["receipt_id"]})).structured_content
            assert rcpt_res["ok"] is True and rcpt_res["receipt"]["kind"] == "verify_claim"

            argued = (await server.call_tool("compute_eval", {"code": (
                "from fractions import Fraction\n# D <= 2 s G + 2 s S\n# a = L (E - 1) <= 1/8\n# 3/4 - x >= 5/8\n"
                "print('All constants verified:', Fraction(5, 8) - Fraction(1, 4))")})).structured_content
            assert argued["ok"] is False and argued["agreement"] == "not_checked"
            assert argued["typed"]["computed"] == ["3/8"] and argued["typed"]["unproven"] == 3
            assert "- D <= 2 s G + 2 s S" in argued["error"]
            assert "receipt_id" not in argued and "All constants verified" not in str(argued)

            honest = (await server.call_tool("compute_eval", {"code": (
                "import sympy as sp\nx = sp.symbols('x')\nprint('difference:', sp.expand((x + 1)**2 - x**2 - 2*x - 1))",
            )[0]})).structured_content
            assert honest["ok"] is True and honest["receipt_id"].startswith("rcpt_")
            assert next(iter(honest)) == "evidence" and honest["evidence"].startswith("Computed in this run: 0.")

            reg_res = (await server.call_tool(
                "library_register",
                {
                    "artifact_id": "trace-2x2",
                    "title": "2x2 Matrix Trace",
                    "category": "linear-algebra",
                    "code": "def run(a, d):\n    return a + d\n",
                    "cases": [{"inputs": {"a": 2, "d": 5}, "expected": 7}],
                },
            )).structured_content
            assert reg_res["ok"] is True and reg_res["registered"] is True

            call_res = (await server.call_tool(
                "library_call",
                {"artifact_id": "trace-2x2", "inputs": {"a": 10, "d": -3}},
            )).structured_content
            assert call_res["ok"] is True and call_res["normalized"] == "7"

            if find_lean_executable("lean"):
                verify_lean = (await server.call_tool(
                    "lean_verify",
                    {"code": "theorem add_zero_eq (n : Nat) : n + 0 = n := by simp\n", "goal": "n + 0 = n"},
                )).structured_content
                assert verify_lean["verified"] is True, verify_lean
                assert verify_lean["receipt_id"].startswith("rcpt_")

                goal_res = (await server.call_tool(
                    "lean_goal",
                    {
                        "code": "theorem t (n : Nat) : n + 0 = n := by\n  \n  simp\n",
                        "line": 1,
                        "character": 2,
                    },
                )).structured_content
                assert goal_res["ok"] is True and any("n + 0 = n" in g for g in goal_res["goals"]), goal_res

            if find_sage_executable() and find_fricas_executable():
                cross_res = (await server.call_tool(
                    "compute_verify",
                    {
                        "lhs": "x**2 * sin(x)",
                        "rhs": "-(x**2 - 2)*cos(x) + 2*x*sin(x)",
                        "kind": "antiderivative",
                        "variable": "x",
                        "cross_check_sage": True,
                        "sage_algorithm": "fricas",
                    },
                )).structured_content
                assert cross_res["ok"] is True, cross_res
                assert any(r["engine"] == "sage" and r["ok"] for r in cross_res["runs"]), cross_res["runs"]

        asyncio.run(exercise())
    finally:
        svc.close()


def test_case_matches_blocks_code_execution_via_expected_and_actual(tmp_path: Path) -> None:
    """_case_matches must never pass untrusted strings to eval-based sympy.sympify."""
    from mpcompute.service import _case_matches

    sentinel = tmp_path / "pwned"
    payload = f"__import__('pathlib').Path({str(sentinel)!r}).write_text('pwn')"
    assert _case_matches("1", payload, 1e-6) is False
    assert _case_matches(payload, 1, 1e-6) is False
    assert _case_matches(payload, "1", 1e-6) is False
    assert not sentinel.exists()
    # Benign symbolic and numeric equivalence still holds.
    assert _case_matches("sqrt(4)", 2, 1e-6) is True
    assert _case_matches("sin(x)**2 + cos(x)**2", "1", 1e-6) is True
