"""Real Lean 4.33.1 verification, anti-spoofing, and interactive LSP goal inspection tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from mpcompute.lean import (
    LeanChecker,
    LeanSnippetVerifier,
    find_lean_executable,
    lean_code_mask,
    split_import_header,
)


def test_mask_and_split_import_header() -> None:
    code = "-- leading comment\nimport Init\n\ntheorem t : 1 + 1 = 2 := by\n  -- sorry in comment\n  rfl\n"
    header, body = split_import_header(code)
    assert "import Init" in header
    assert "theorem t" in body
    assert "sorry" not in lean_code_mask(code)


def test_real_lean_verify_and_interactive_lsp_goal(tmp_path: Path) -> None:
    binary = find_lean_executable("lean")
    if not binary:
        pytest.skip("Lean 4 executable not installed on host")

    verifier = LeanSnippetVerifier(tmp_path / "sandbox", executable=binary)
    try:
        st = verifier.status(force=True)
        assert st["available"] is True
        assert st["binary"] == binary

        ok = verifier.verify("theorem add_comm_nat (a b : Nat) : a + b = b + a := by omega\n")
        assert ok["verified"] is True, ok
        assert ok["status"] == "verified"

        spoof = verifier.verify("axiom fake_truth : 1 = 2\ntheorem bad : 1 = 2 := fake_truth\n")
        assert spoof["verified"] is False
        assert spoof["status"] == "custom_axioms"
        assert "fake_truth" in spoof["custom_axioms"]

        partial = verifier.verify("theorem incomplete (n : Nat) : n = n := by sorry\n")
        assert partial["verified"] is False
        assert partial["status"] == "partial_sorry"

        goal = verifier.inspect_goal(
            "theorem add_comm_step (a b : Nat) : a + b = b + a := by\n  \n  omega\n",
            line=1,
            character=2,
            timeout_s=20.0,
        )
        assert goal["ok"] is True, goal
        assert goal["goals"], goal
        assert "a + b = b + a" in goal["goals"][0]

        # Re-querying reuses the warm lean --server cleanly with isolated document URIs.
        goal2 = verifier.inspect_goal(
            "theorem mul_zero_step (n : Nat) : n * 0 = 0 := by\n  \n  simp\n",
            line=1,
            character=2,
            timeout_s=20.0,
        )
        assert goal2["ok"] is True, goal2
        assert any("n * 0 = 0" in g for g in goal2["goals"]), goal2

        bad_pos = verifier.inspect_goal("theorem x : True := trivial\n", line=-1, character=0)
        assert bad_pos["ok"] is False

        # File-based LeanChecker also works on a real file.
        src = tmp_path / "sample.lean"
        src.write_text("theorem file_ok : 2 + 2 = 4 := rfl\n", encoding="utf-8")
        res = LeanChecker(executable=binary).verify(src, "file_ok")
        assert res.verified is True, res
    finally:
        verifier.close()
