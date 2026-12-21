"""Unified deterministic compute service coordinating Python/SymPy, Sage+FriCAS, Lean 4, and ComputeLibrary."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
from pathlib import Path
from typing import Any

import mpmath
import numpy
import scipy
import sympy

from mpcore.paths import plugin_state_dir

from mpcompute.latex import latex_to_compute, parse_cas_command, parse_latex_matrix, split_top_level_relation
from mpcompute.lean import LeanSnippetVerifier
from mpcompute.library import ComputeLibrary, default_compute_root
from mpcompute.models import (
    ArtifactCase,
    Assumption,
    ComputeArtifactSpec,
    ComputeResult,
    DiagnosticNote,
    EngineRun,
    ReceiptRecord,
)
from mpcompute.python_engine import PythonComputeWorker, _read_math, inspect_expression
from mpcompute.sage_engine import SageComputeWorker


_LATEX_HINT_CHARS = frozenset("\\$−–×·÷≤≥≠π∞√")


def _maybe_latex(text: str) -> str:
    s = text.strip()
    if not s:
        return ""
    if any(ch in _LATEX_HINT_CHARS for ch in s) or "^{" in s or "_{" in s:
        return latex_to_compute(s)
    return s


def _safe_preview_value(expr: Any) -> str:
    """Safely evaluate small constant expressions for live instant-bar previews without spawning a worker."""
    if not isinstance(expr, sympy.Expr) or expr.free_symbols:
        return ""
    if expr.atoms(sympy.Integral, sympy.Derivative, sympy.Sum, sympy.Product, sympy.Limit):
        return ""
    try:
        for p in expr.atoms(sympy.Pow):
            if p.exp.is_number:
                if abs(complex(p.exp.evalf())) > 200:
                    return ""
        for f in expr.atoms(sympy.factorial):
            if f.args[0].is_number and abs(complex(f.args[0].evalf())) > 100:
                return ""
        val = expr.doit()
        num = val.evalf(12)
        if num.is_real:
            fv = float(num)
            if not math.isfinite(fv):
                return ""
            num_str = f"{fv:.10g}"
            if val.is_Integer:
                return f"= {int(val)}"
            if val.is_Rational:
                return f"= {val} ≈ {num_str}"
            return f"≈ {num_str}" if str(val) != num_str else f"= {num_str}"
    except Exception:
        return ""
    return ""


def _parse_assumptions(raw: Sequence[Assumption | Mapping[str, Any]] | None) -> list[Assumption]:
    out: list[Assumption] = []
    for item in raw or ():
        if isinstance(item, Assumption):
            out.append(item)
        else:
            out.append(Assumption.model_validate(item))
    return out


def _case_matches(actual_repr: str, expected: Any, tol: float) -> bool:
    if expected is None:
        return True
    actual_str = actual_repr.strip()
    if isinstance(expected, bool):
        return actual_str == repr(expected)
    if isinstance(expected, (int, float)):
        try:
            actual_val = complex(sympy.sympify(actual_str).evalf())
            if abs(actual_val.imag) > tol:
                return False
            return math.isclose(actual_val.real, float(expected), rel_tol=tol, abs_tol=tol)
        except Exception:
            return False
    if isinstance(expected, str):
        if actual_str == expected.strip() or actual_str == repr(expected):
            return True
        try:
            diff = sympy.simplify(sympy.sympify(actual_str) - sympy.sympify(expected))
            return diff == 0
        except Exception:
            return False
    return actual_str == repr(expected)


def _artifact_call_script(spec: ComputeArtifactSpec) -> str:
    err_msg = f"Artifact entrypoint {spec.entrypoint!r} is not callable."
    return (
        f"{spec.code}\n\n"
        f"_mp_fn = globals().get({spec.entrypoint!r})\n"
        "if not callable(_mp_fn):\n"
        f"    raise NameError({err_msg!r})\n"
        "_mp_in = inputs if isinstance(inputs, dict) else {}\n"
        "result = _mp_fn(**_mp_in)\n"
    )


class ComputeService:
    """Coordinate deterministic math engines, verification, GoSFAP artifact library, and receipts."""

    def __init__(
        self,
        *,
        root: Path | str | None = None,
        lean_sandbox: Path | str | None = None,
        lean_executable: str = "lean",
        lean_project_roots: Sequence[Path | str] = (),
        sage_bin: str | None = None,
        fricas_bin: str | None = None,
        python_idle_timeout_s: float = 300.0,
        sage_idle_timeout_s: float = 600.0,
    ) -> None:
        resolved_root = default_compute_root() if root is None else Path(root).expanduser().resolve()
        self.library = ComputeLibrary(resolved_root)
        self.outputs_dir = self.library.root / "outputs"
        self._python = PythonComputeWorker(idle_timeout_s=python_idle_timeout_s)
        self._sage = SageComputeWorker(sage_bin, fricas_bin=fricas_bin, idle_timeout_s=sage_idle_timeout_s)
        if lean_sandbox is not None:
            sandbox = Path(lean_sandbox).expanduser().resolve()
        else:
            sandbox = self.library.root / "lean-sandbox"
            if root is None:
                ws_sandbox = plugin_state_dir("workspace") / "lean-sandbox"
                if (ws_sandbox / ".lake").is_dir() or (ws_sandbox / "lakefile.toml").is_file():
                    sandbox = ws_sandbox.resolve()
        self._lean = LeanSnippetVerifier(
            sandbox,
            executable=lean_executable,
            project_roots=lean_project_roots,
        )

    @property
    def lean(self) -> LeanSnippetVerifier:
        """Return the shared Lean 4 verifier + interactive LSP client."""
        return self._lean

    def inspect(
        self,
        expr: str,
        *,
        rhs: str = "",
        relation: str = "==",
        assumptions: Sequence[Assumption | Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        """Parse and audit one expression, LaTeX matrix, or LHS/RHS claim without executing arbitrary code."""
        parsed = _parse_assumptions(assumptions)
        raw_left = expr.strip()
        raw_right = rhs.strip()
        if not raw_right:
            cas = parse_cas_command(raw_left)
            if cas is not None:
                cmd, cas_args = cas
                return {
                    "ok": True,
                    "kind": "plot" if cmd == "plot" else "cas",
                    "preview_kind": "plot" if cmd == "plot" else "cas",
                    "preview_value": "",
                    "expr": raw_left,
                    "rhs": "",
                    "relation": "",
                    "normalized": f"{cmd}({', '.join(cas_args)})",
                    "latex": raw_left,
                    "assumptions": [],
                    "diagnostics": [],
                }
            mat_rows = parse_latex_matrix(raw_left)
            if mat_rows is not None:
                return {
                    "ok": True,
                    "kind": "matrix",
                    "preview_kind": "matrix",
                    "preview_value": "",
                    "expr": raw_left,
                    "rhs": "",
                    "relation": "",
                    "normalized": str(mat_rows),
                    "latex": raw_left,
                    "shape": [len(mat_rows), len(mat_rows[0])],
                    "assumptions": [],
                    "diagnostics": [],
                }
            split = split_top_level_relation(raw_left)
            if split is not None:
                raw_left, relation, raw_right = split
        left_text = _maybe_latex(raw_left)
        right_text = _maybe_latex(raw_right)
        left_domains, left_notes = inspect_expression(left_text, parsed)
        all_domains = list(left_domains)
        all_notes = list(left_notes)
        if right_text:
            right_domains, right_notes = inspect_expression(right_text, all_domains)
            all_domains = list({item.name: item for item in (*all_domains, *right_domains)}.values())
            all_notes = list({(n.code, n.message): n for n in (*all_notes, *right_notes)}.values())
        ok = not any(note.severity == "error" for note in all_notes)
        normalized = ""
        latex = ""
        preview_kind = "claim" if right_text else "eval"
        preview_value = ""
        if ok:
            domain_map = {item.name: item.domain for item in all_domains}
            try:
                l_expr, _ = _read_math(left_text, domain_map)
                if right_text:
                    r_expr, _ = _read_math(right_text, domain_map)
                    normalized = f"{l_expr} {relation} {r_expr}"
                    rel_tex = {
                        "==": "=",
                        "<=": r"\le",
                        ">=": r"\ge",
                        "<": "<",
                        ">": ">",
                        "antiderivative": r"\xmapsto{\int}",
                    }.get(relation, relation)
                    latex = f"{sympy.latex(l_expr)} {rel_tex} {sympy.latex(r_expr)}"
                else:
                    normalized = str(l_expr)
                    latex = sympy.latex(l_expr)
                    if isinstance(l_expr, sympy.Expr) and l_expr.atoms(sympy.Integral):
                        preview_kind = "integral"
                    elif len(left_text) <= 256:
                        preview_value = _safe_preview_value(l_expr)
            except Exception:
                normalized = f"{left_text} {relation} {right_text}".strip() if right_text else left_text
        return {
            "ok": ok,
            "kind": "claim" if right_text else "eval",
            "preview_kind": preview_kind,
            "preview_value": preview_value,
            "expr": left_text,
            "rhs": right_text,
            "relation": relation,
            "normalized": normalized,
            "latex": latex,
            "assumptions": [item.model_dump(mode="json") for item in all_domains],
            "diagnostics": [note.model_dump(mode="json") for note in all_notes],
        }

    def quick_compute(
        self,
        *,
        latex: str = "",
        ascii: str = "",
        expr: str = "",
        mode: str = "auto",
        assumptions: Sequence[Assumption | Mapping[str, Any]] = (),
        variable: str = "",
        timeout_s: float = 20.0,
        record: bool = True,
    ) -> dict[str, Any]:
        """Smart deterministic fast-path accepting MathLive LaTeX or ASCII math (matrix, claim, calculus, eval, plot)."""
        raw = (latex or ascii or expr).strip()
        if not raw:
            return {
                "ok": False,
                "kind": "eval",
                "input_latex": "",
                "normalized": "",
                "latex": "",
                "result_latex": "",
                "exact_result": "",
                "numeric": "",
                "numeric_approx": "",
                "assumptions": [],
                "diagnostics": [DiagnosticNote(severity="error", code="empty_input", message="Expression is empty.").model_dump(mode="json")],
                "runs": [],
                "counterexamples": [],
                "agreement": "failed",
                "artifacts": [],
                "receipt_id": "",
                "matrix_summary": None,
                "graph": None,
            }
        parsed_assumptions = _parse_assumptions(assumptions)
        input_latex = latex.strip() or raw

        cas = parse_cas_command(raw)
        if cas is not None:
            cmd, cas_args = cas
            if cmd == "plot":
                plot_exprs = [latex_to_compute(a) for a in cas_args]
                res = self._python.quick_plot(plot_exprs, assumptions=parsed_assumptions, timeout_s=timeout_s)
            else:
                res = self._python.quick_cas(cmd, cas_args, assumptions=parsed_assumptions, timeout_s=timeout_s)
            if record:
                rid = self.library.record_receipt(
                    kind="quick",
                    request={"latex": latex, "ascii": ascii, "expr": expr, "command": cmd, "args": cas_args},
                    result=res,
                )
                res = res.model_copy(update={"receipt_id": rid})
            run_details = res.runs[0].details if res.runs else {}
            numeric = str(run_details.get("numeric") or "")
            payload = res.model_dump(mode="json")
            payload.update(
                input_latex=input_latex,
                result_latex=res.latex,
                exact_result=res.normalized,
                numeric=numeric,
                numeric_approx=numeric,
            )
            return payload

        mat_rows = parse_latex_matrix(raw)
        if mat_rows is not None or mode == "matrix":
            if mat_rows is None:
                return {
                    "ok": False,
                    "kind": "matrix",
                    "input_latex": input_latex,
                    "normalized": raw,
                    "latex": "",
                    "result_latex": "",
                    "exact_result": "",
                    "numeric": "",
                    "numeric_approx": "",
                    "assumptions": [],
                    "diagnostics": [DiagnosticNote(severity="error", code="matrix_input", message="Could not parse matrix syntax.").model_dump(mode="json")],
                    "runs": [],
                    "counterexamples": [],
                    "agreement": "failed",
                    "artifacts": [],
                    "receipt_id": "",
                    "matrix_summary": None,
                    "graph": None,
                }
            res = self.analyze_matrix(mat_rows, timeout_s=timeout_s, record=record)
            payload = res.model_dump(mode="json")
            payload.update(
                input_latex=res.latex or input_latex,
                result_latex=res.latex,
                exact_result=res.normalized,
                numeric="",
                numeric_approx="",
            )
            return payload

        rel_split = split_top_level_relation(raw)
        if rel_split is not None or mode == "verify":
            if rel_split is None:
                lhs_norm, rel, rhs_norm = latex_to_compute(raw), "==", "0"
            else:
                lhs_raw, rel, rhs_raw = rel_split
                lhs_norm, rhs_norm = latex_to_compute(lhs_raw), latex_to_compute(rhs_raw)
            res = self.verify_claim(
                lhs_norm,
                rhs_norm,
                relation=rel,
                assumptions=parsed_assumptions,
                variable=variable,
                timeout_s=timeout_s,
                record=record,
            )
            payload = res.model_dump(mode="json")
            payload.update(
                input_latex=input_latex,
                result_latex=res.latex,
                exact_result=res.normalized,
                numeric="",
                numeric_approx="",
            )
            return payload

        norm = latex_to_compute(raw)
        res = self._python.quick_eval(norm, assumptions=parsed_assumptions, timeout_s=timeout_s)
        if mode == "plot" and res.ok:
            res = res.model_copy(update={"kind": "plot"})
        if record:
            rid = self.library.record_receipt(
                kind="quick",
                request={
                    "latex": latex,
                    "ascii": ascii,
                    "expr": expr,
                    "normalized_input": norm,
                    "mode": mode,
                    "assumptions": [a.model_dump(mode="json") for a in parsed_assumptions],
                },
                result=res,
            )
            res = res.model_copy(update={"receipt_id": rid})
        run_details = res.runs[0].details if res.runs else {}
        numeric = str(run_details.get("numeric") or "")
        in_tex = latex.strip() or str(run_details.get("input_latex") or raw)
        payload = res.model_dump(mode="json")
        payload.update(
            input_latex=in_tex,
            result_latex=res.latex,
            exact_result=res.normalized,
            numeric=numeric,
            numeric_approx=numeric,
        )
        return payload

    def close(self) -> None:
        """Cleanly terminate all lazy engine workers and close the local SQLite library."""
        for component in (self._python, self._sage, self._lean, self.library):
            try:
                component.close()
            except Exception:
                pass

    def status(self) -> dict[str, Any]:
        """Return non-spawning availability and version telemetry across all math engines and library."""
        return {
            "ok": True,
            "python": {
                "available": True,
                "sympy": sympy.__version__,
                "numpy": numpy.__version__,
                "scipy": scipy.__version__,
                "mpmath": mpmath.__version__,
            },
            "sage": self._sage.status(),
            "lean": self._lean.status(),
            "library": self.library.stats(),
        }

    def evaluate(
        self,
        code: str,
        *,
        inputs: Mapping[str, Any] | None = None,
        timeout_s: float = 20.0,
        save_plots: bool = True,
        record: bool = True,
    ) -> ComputeResult:
        """Evaluate symbolic or numerical Python code in a fresh isolated namespace."""
        artifact_dir = self.outputs_dir if save_plots else None
        run = self._python.eval_code(code, inputs=inputs, timeout_s=timeout_s, artifact_dir=artifact_dir)
        saved_artifacts = list(run.details.get("artifacts") or [])
        result = ComputeResult(
            ok=run.ok,
            kind="eval",
            normalized=run.result,
            latex=run.latex,
            runs=[run],
            agreement="single_engine" if run.ok else "failed",
            artifacts=[str(p) for p in saved_artifacts],
            diagnostics=(
                []
                if run.ok
                else [DiagnosticNote(severity="error", code="eval_error", message=run.error or "Evaluation failed.")]
            ),
        )
        if record:
            rid = self.library.record_receipt(
                kind="eval",
                request={"code": code, "inputs": dict(inputs or {})},
                result=result,
            )
            result = result.model_copy(update={"receipt_id": rid})
        return result

    def verify_claim(
        self,
        lhs: str,
        rhs: str,
        *,
        relation: str = "==",
        assumptions: Sequence[Assumption | Mapping[str, Any]] = (),
        kind: str = "identity",
        variable: str = "",
        cross_check_sage: bool = False,
        sage_algorithm: str = "fricas",
        timeout_s: float = 25.0,
        record: bool = True,
    ) -> ComputeResult:
        """Audit assumptions, probe multi-domain counterexamples, and optionally cross-check with Sage/FriCAS."""
        parsed_assumptions = _parse_assumptions(assumptions)
        lhs_norm = _maybe_latex(lhs)
        rhs_norm = _maybe_latex(rhs)
        result = self._python.verify_claim(
            lhs_norm,
            rhs_norm,
            relation=relation,
            assumptions=parsed_assumptions,
            kind=kind,
            variable=variable,
            timeout_s=timeout_s,
        )
        if cross_check_sage and (kind == "antiderivative" or relation == "antiderivative") and variable:
            sage_run = self._sage.cross_check_integral(
                lhs_norm,
                var=variable,
                algorithm=sage_algorithm,
                timeout_s=timeout_s,
            )
            runs = [*result.runs, sage_run]
            diagnostics = list(result.diagnostics)
            if not sage_run.ok:
                diagnostics.append(
                    DiagnosticNote(
                        severity="warning",
                        code="sage_cross_check_failed",
                        message=f"Independent Sage ({sage_algorithm}) cross-check failed: {sage_run.error}",
                    )
                )
            result = result.model_copy(update={"runs": runs, "diagnostics": diagnostics})
        if record:
            rid = self.library.record_receipt(
                kind="verify_claim",
                request={
                    "lhs": lhs,
                    "rhs": rhs,
                    "relation": relation,
                    "kind": kind,
                    "variable": variable,
                    "assumptions": [a.model_dump(mode="json") for a in parsed_assumptions],
                    "cross_check_sage": cross_check_sage,
                    "sage_algorithm": sage_algorithm,
                },
                result=result,
            )
            result = result.model_copy(update={"receipt_id": rid})
        return result

    def analyze_matrix(
        self,
        matrix_data: Sequence[Sequence[str | int | float]],
        *,
        timeout_s: float = 20.0,
        record: bool = True,
    ) -> ComputeResult:
        """Run exact SymPy + numerical SciPy matrix analysis with singularity and conditioning checks."""
        result = self._python.analyze_matrix(matrix_data, timeout_s=timeout_s)
        if record:
            rid = self.library.record_receipt(
                kind="matrix",
                request={"matrix": [list(row) for row in matrix_data]},
                result=result,
            )
            result = result.model_copy(update={"receipt_id": rid})
        return result

    def run_sage(
        self,
        code: str,
        *,
        preparse: bool = True,
        inputs: Mapping[str, Any] | None = None,
        timeout_s: float = 30.0,
        record: bool = True,
    ) -> ComputeResult:
        """Execute SageMath code via the on-demand brew Sage worker with isolated namespaces."""
        run = self._sage.eval_sage(code, preparse=preparse, inputs=inputs, timeout_s=timeout_s)
        result = ComputeResult(
            ok=run.ok,
            kind="sage",
            normalized=run.result,
            latex=run.latex,
            runs=[run],
            agreement="single_engine" if run.ok else "failed",
            diagnostics=(
                []
                if run.ok
                else [DiagnosticNote(severity="error", code="sage_error", message=run.error or "Sage execution failed.")]
            ),
        )
        if record:
            rid = self.library.record_receipt(
                kind="sage",
                request={"code": code, "preparse": preparse, "inputs": dict(inputs or {})},
                result=result,
            )
            result = result.model_copy(update={"receipt_id": rid})
        return result

    def lean_verify(
        self,
        code: str,
        *,
        goal: str = "",
        timeout_s: float = 150.0,
        record: bool = True,
    ) -> dict[str, Any]:
        """Run two-pass anti-spoofing Lean 4 verification and record an immutable receipt."""
        raw = self._lean.verify(code, timeout_s=timeout_s)
        raw["goal"] = goal.strip()
        if record:
            verified = bool(raw.get("verified"))
            run = EngineRun(
                engine="lean4",
                engine_version=str(raw.get("version") or ""),
                ok=verified,
                result=str(raw.get("status") or ""),
                stdout=str(raw.get("diagnostics") or ""),
                error=str(raw.get("error") or ""),
                elapsed_ms=int(raw.get("elapsed_ms") or 0),
                details={
                    "axioms": list(raw.get("axioms") or []),
                    "custom_axioms": list(raw.get("custom_axioms") or []),
                    "sorry_count": int(raw.get("sorry_count") or 0),
                    "checked_declarations": int(raw.get("checked_declarations") or 0),
                },
            )
            receipt_result = ComputeResult(
                ok=verified,
                kind="lean_verify",
                normalized=str(raw.get("status") or ""),
                runs=[run],
                agreement="proved" if verified else "failed",
            )
            raw["receipt_id"] = self.library.record_receipt(
                kind="lean_verify",
                request={"code": code, "goal": raw["goal"]},
                result=receipt_result,
            )
        return raw

    def lean_goal(
        self,
        code: str,
        line: int,
        character: int,
        *,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Inspect interactive Lean 4 LSP tactic goals and diagnostics at 0-based (line, character)."""
        return self._lean.inspect_goal(code, line, character, timeout_s=timeout_s)

    def _run_artifact_cases(self, spec: ComputeArtifactSpec, *, timeout_s: float) -> dict[str, Any]:
        case_results: list[dict[str, Any]] = []
        engine_version = ""
        all_passed = True

        if spec.engine == "lean":
            lean_res = self._lean.verify(spec.code, timeout_s=max(timeout_s, 60.0))
            engine_version = str(lean_res.get("version") or "")
            passed = bool(lean_res.get("verified"))
            all_passed = passed
            case_results.append({
                "kind": "lean_compile",
                "passed": passed,
                "status": lean_res.get("status"),
                "error": lean_res.get("error", ""),
            })
        else:
            script = _artifact_call_script(spec)
            for idx, case in enumerate(spec.cases):
                if spec.engine == "python":
                    run = self._python.eval_code(script, inputs=case.inputs, timeout_s=timeout_s)
                else:
                    run = self._sage.eval_sage(script, preparse=True, inputs=case.inputs, timeout_s=timeout_s)
                engine_version = engine_version or run.engine_version
                if case.expect_error:
                    passed = not run.ok
                else:
                    passed = run.ok and _case_matches(run.result, case.expected, case.tol)
                all_passed = all_passed and passed
                case_results.append({
                    "index": idx,
                    "passed": passed,
                    "ok": run.ok,
                    "result": run.result,
                    "expected": case.expected,
                    "error": run.error,
                })

        lean_proof: dict[str, Any] | None = None
        if spec.lean_code.strip():
            lean_res = self._lean.verify(spec.lean_code, timeout_s=max(timeout_s, 60.0))
            lean_ok = bool(lean_res.get("verified"))
            all_passed = all_passed and lean_ok
            lean_proof = {"verified": lean_ok, "status": lean_res.get("status"), "version": lean_res.get("version", "")}

        summary = (
            f"{sum(1 for c in case_results if c['passed'])}/{len(case_results)} cases passed"
            if case_results
            else "no regression cases"
        )
        if lean_proof is not None:
            summary += f"; lean={lean_proof['status']}"
        return {
            "passed": all_passed,
            "engine_version": engine_version,
            "summary": summary,
            "details": {"summary": summary, "cases": case_results, "lean_proof": lean_proof},
        }

    def library_search(
        self,
        query: str = "",
        *,
        category: str = "",
        engine: str = "",
        tag: str = "",
        limit: int = 20,
    ) -> dict[str, Any]:
        """Search GoSFAP executable artifacts in the local ComputeLibrary."""
        items = self.library.search_artifacts(query, category=category, engine=engine, tag=tag, limit=limit)
        return {"ok": True, "count": len(items), "artifacts": items}

    def library_get(self, artifact_id: str) -> dict[str, Any] | None:
        """Fetch a single ComputeLibrary artifact spec and its verification history."""
        return self.library.get_artifact(artifact_id)

    def library_register(
        self,
        spec: ComputeArtifactSpec | Mapping[str, Any],
        *,
        run_cases: bool = True,
        require_verified: bool = True,
        overwrite: bool = True,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Validate, optionally regression-test, and register a GoSFAP executable artifact."""
        validated = ComputeArtifactSpec.model_validate(spec.model_dump() if isinstance(spec, ComputeArtifactSpec) else spec)
        verification: dict[str, Any] | None = None
        if run_cases and (validated.cases or validated.engine == "lean" or validated.lean_code.strip()):
            verification = self._run_artifact_cases(validated, timeout_s=timeout_s)
            if require_verified and not verification["passed"]:
                return {
                    "ok": False,
                    "registered": False,
                    "id": validated.id,
                    "error": f"Artifact verification failed: {verification['summary']}",
                    "verification": verification,
                }
        stored = self.library.register_artifact(validated, verification=verification, overwrite=overwrite)
        return {"ok": True, "registered": True, "artifact": stored, "verification": verification}

    def library_call(
        self,
        artifact_id: str,
        inputs: Mapping[str, Any] | None = None,
        *,
        timeout_s: float = 30.0,
        record: bool = True,
    ) -> ComputeResult:
        """Invoke a registered executable artifact by ID with validated inputs and record a receipt."""
        entry = self.library.get_artifact(artifact_id)
        if entry is None:
            return ComputeResult(
                ok=False,
                kind="library_call",
                agreement="failed",
                diagnostics=[DiagnosticNote(severity="error", code="artifact_not_found", message=f"Unknown artifact: {artifact_id}")],
            )
        spec = ComputeArtifactSpec.model_validate(entry["spec"])
        if spec.engine == "lean":
            lean_res = self._lean.verify(spec.code, timeout_s=max(timeout_s, 60.0))
            verified = bool(lean_res.get("verified"))
            run = EngineRun(
                engine="lean4",
                engine_version=str(lean_res.get("version") or ""),
                ok=verified,
                result=str(lean_res.get("status") or ""),
                stdout=str(lean_res.get("diagnostics") or ""),
                error=str(lean_res.get("error") or ""),
                elapsed_ms=int(lean_res.get("elapsed_ms") or 0),
            )
            result = ComputeResult(
                ok=verified,
                kind="library_call",
                normalized=spec.math_spec or str(lean_res.get("status") or ""),
                assumptions=list(spec.assumptions),
                runs=[run],
                agreement="proved" if verified else "failed",
            )
        else:
            script = _artifact_call_script(spec)
            if spec.engine == "python":
                run = self._python.eval_code(script, inputs=inputs, timeout_s=timeout_s, artifact_dir=self.outputs_dir)
            else:
                run = self._sage.eval_sage(script, preparse=True, inputs=inputs, timeout_s=timeout_s)
            saved_artifacts = [str(p) for p in (run.details.get("artifacts") or [])]
            result = ComputeResult(
                ok=run.ok,
                kind="library_call",
                normalized=run.result,
                latex=run.latex,
                assumptions=list(spec.assumptions),
                runs=[run],
                agreement="single_engine" if run.ok else "failed",
                artifacts=saved_artifacts,
                diagnostics=(
                    []
                    if run.ok
                    else [DiagnosticNote(severity="error", code="artifact_execution_error", message=run.error)]
                ),
            )
        if record:
            rid = self.library.record_receipt(
                kind="library_call",
                request={"artifact_id": spec.id, "inputs": dict(inputs or {})},
                result=result,
                artifact_id=spec.id,
            )
            result = result.model_copy(update={"receipt_id": rid})
        return result

    def library_verify(self, artifact_id: str = "", *, timeout_s: float = 30.0) -> dict[str, Any]:
        """Re-run regression cases on one artifact (or the entire library) to guard against bit-rot."""
        targets: list[dict[str, Any]]
        if artifact_id.strip():
            one = self.library.get_artifact(artifact_id.strip())
            if one is None:
                return {"ok": False, "error": f"Unknown artifact: {artifact_id}", "results": []}
            targets = [one]
        else:
            listed = self.library.list_artifacts(limit=500)
            targets = [item for entry in listed if (item := self.library.get_artifact(entry["id"])) is not None]

        reports: list[dict[str, Any]] = []
        all_ok = True
        for item in targets:
            spec = ComputeArtifactSpec.model_validate(item["spec"])
            ver = self._run_artifact_cases(spec, timeout_s=timeout_s)
            self.library.record_verification(
                spec.id,
                passed=ver["passed"],
                engine_version=ver["engine_version"],
                details=ver["details"],
            )
            all_ok = all_ok and bool(ver["passed"])
            reports.append({"id": spec.id, "passed": ver["passed"], "summary": ver["summary"], "details": ver["details"]})
        return {"ok": all_ok, "checked": len(reports), "results": reports}

    def get_receipt(self, receipt_id: str) -> ReceiptRecord | None:
        """Fetch an immutable persisted computation receipt by ID."""
        return self.library.get_receipt(receipt_id)

    def list_receipts(self, *, kind: str = "", artifact_id: str = "", limit: int = 50) -> list[ReceiptRecord]:
        """List immutable receipts newest first, optionally filtered by kind and artifact."""
        return self.library.list_receipts(kind=kind, artifact_id=artifact_id, limit=limit)


__all__ = ["ComputeService"]
