"""Unified deterministic compute service coordinating Python, Sage+FriCAS, Julia, Octave, Lean 4, and ComputeLibrary."""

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

from mpcompute.jobs import ComputeJobManager, current_job
from mpcompute.julia_engine import JuliaComputeWorker
from mpcompute.latex import ParsedComputeInput, latex_to_compute, parse_input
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
from mpcompute.octave_engine import OctaveComputeWorker
from mpcompute.python_engine import PythonComputeWorker, _read_math, inspect_expression
from mpcompute.sage_engine import SageComputeWorker
from mpcompute.typed_text import ARGUED, mark_typed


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


def _safe_math_expr(text: str) -> Any:
    """Parse a mathematical value string with the AST allowlist instead of eval-based ``sympy.sympify``."""
    cleaned = text.strip()
    if not cleaned:
        raise ValueError("Empty expression.")
    expr, _ = _read_math(cleaned, {}, evaluate=True)
    return expr


_MISSING = object()


def _value_matches(actual: Any, expected: Any, tol: float) -> bool:
    """Compare decoded values from engines that report results as JSON instead of Python literals."""
    if isinstance(actual, bool) or isinstance(expected, bool):
        return actual is expected
    if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        return math.isclose(actual, expected, rel_tol=tol, abs_tol=tol)
    if isinstance(actual, list) and isinstance(expected, (list, tuple)):
        return len(actual) == len(expected) and all(_value_matches(a, e, tol) for a, e in zip(actual, expected))
    if isinstance(actual, dict) and isinstance(expected, Mapping):
        return actual.keys() == expected.keys() and all(_value_matches(actual[k], expected[k], tol) for k in actual)
    return actual == expected


def _case_matches(actual_repr: str, expected: Any, tol: float, value: Any = _MISSING) -> bool:
    if expected is None:
        return True
    if value is not _MISSING:
        return _value_matches(value, expected, tol)
    actual_str = actual_repr.strip()
    if isinstance(expected, bool):
        return actual_str == repr(expected)
    if isinstance(expected, (int, float)):
        try:
            actual_val = complex(_safe_math_expr(actual_str).evalf())
            if abs(actual_val.imag) > tol:
                return False
            return math.isclose(actual_val.real, float(expected), rel_tol=tol, abs_tol=tol)
        except Exception:
            return False
    if isinstance(expected, str):
        if actual_str == expected.strip() or actual_str == repr(expected):
            return True
        try:
            diff = sympy.simplify(_safe_math_expr(actual_str) - _safe_math_expr(expected))
            return diff == 0
        except Exception:
            return False
    return actual_str == repr(expected)


def _artifact_call_script(spec: ComputeArtifactSpec) -> str:
    """Source that calls the entrypoint with ``inputs``: keyword arguments, or one struct in Octave."""
    if spec.engine == "julia":
        return (f"{spec.code}\n\nresult = {spec.entrypoint}(; "
                "(Symbol(name) => value for (name, value) in inputs)...)\n")
    if spec.engine == "octave":
        return f"1;\n{spec.code}\n\nresult = {spec.entrypoint}(inputs);\n"
    err_msg = f"Artifact entrypoint {spec.entrypoint!r} is not callable."
    return (
        f"{spec.code}\n\n"
        f"_mp_fn = globals().get({spec.entrypoint!r})\n"
        "if not callable(_mp_fn):\n"
        f"    raise NameError({err_msg!r})\n"
        "_mp_in = inputs if isinstance(inputs, dict) else {}\n"
        "result = _mp_fn(**_mp_in)\n"
    )


def _run_notes(engine: str, code: str, run: EngineRun, error_code: str) -> list[DiagnosticNote]:
    """Diagnostics of one code run: its error, what it only typed, or that it showed nothing."""
    if not run.ok:
        return [DiagnosticNote(severity="error", code=error_code, message=run.error or "Execution failed.")]
    if engine in ("python", "sage"):
        return mark_typed(code, run)
    if run.result or run.stdout.strip() or run.details:
        return []
    return [DiagnosticNote(severity="warning", code="nothing_computed",
                           message="This run produced no value and printed nothing.")]


def _judged(result: ComputeResult) -> ComputeResult:
    """A run whose script argues instead of computing is no successful check."""
    if any(note.code == ARGUED for note in result.diagnostics):
        return result.model_copy(update={"ok": False, "agreement": "not_checked"})
    return result


def _marked(record: ReceiptRecord) -> ReceiptRecord:
    """Tell typed text from computed values in records saved before runs carried that mark."""
    code = record.request.get("code")
    if record.kind not in ("eval", "sage") or not isinstance(code, str) or any(
            "typed" in run.details for run in record.result.runs):
        return record
    notes = [note for run in record.result.runs for note in mark_typed(code, run)]
    result = record.result.model_copy(update={"diagnostics": [*record.result.diagnostics, *notes]})
    return record.model_copy(update={"result": _judged(result)})


def quick_payload(
    result: ComputeResult, parsed_input: ParsedComputeInput, numeric: str = "", *, input_latex: str = "",
) -> dict[str, Any]:
    """Shape a ``ComputeResult`` into the flat ``quick_compute`` JSON payload."""
    return {
        **result.model_dump(mode="json"),
        "input_latex": input_latex or parsed_input.raw,
        "result_latex": result.latex,
        "exact_result": result.normalized,
        "numeric": numeric,
        "numeric_approx": numeric,
    }


def _quick_error_payload(
    *, kind: str, code: str, message: str, parsed_input: ParsedComputeInput, input_latex: str = "", normalized: str = "",
) -> dict[str, Any]:
    res = ComputeResult(ok=False, kind=kind, normalized=normalized, agreement="failed",
                        diagnostics=[DiagnosticNote(severity="error", code=code, message=message)])
    payload = quick_payload(res, parsed_input, "", input_latex=input_latex)
    if not input_latex and parsed_input.kind == "empty":
        payload["input_latex"] = ""
    return payload


class ComputeService:
    """Coordinate deterministic math engines, verification, saved-code artifact library, and receipts."""

    def __init__(
        self,
        *,
        root: Path | str | None = None,
        lean_sandbox: Path | str | None = None,
        lean_executable: str = "lean",
        lean_project_roots: Sequence[Path | str] = (),
        sage_bin: str | None = None,
        fricas_bin: str | None = None,
        julia_root: Path | str | None = None,
        octave_bin: str | None = None,
        python_idle_timeout_s: float = 300.0,
        sage_idle_timeout_s: float = 600.0,
        julia_idle_timeout_s: float = 600.0,
    ) -> None:
        resolved_root = default_compute_root() if root is None else Path(root).expanduser().resolve()
        self.library = ComputeLibrary(resolved_root)
        self.outputs_dir = self.library.root / "outputs"
        self._python = PythonComputeWorker(idle_timeout_s=python_idle_timeout_s)
        self._sage = SageComputeWorker(sage_bin, fricas_bin=fricas_bin, idle_timeout_s=sage_idle_timeout_s)
        self._julia = JuliaComputeWorker(julia_root, idle_timeout_s=julia_idle_timeout_s)
        self._octave = OctaveComputeWorker(octave_bin)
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
        self.jobs = ComputeJobManager(self.library, self.runtime_states)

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
        intent = parse_input(expr, rhs=rhs or None, mode="auto", relation=relation)
        if intent.kind in ("cas", "plot"):
            return {"ok": True, "kind": intent.kind, "preview_kind": intent.kind, "preview_value": "",
                    "expr": intent.raw, "rhs": "", "relation": "", "normalized": f"{intent.command}({', '.join(intent.args)})",
                    "latex": intent.raw, "assumptions": [], "diagnostics": []}
        if intent.kind == "matrix" and intent.matrix is not None:
            mat_rows = [list(row) for row in intent.matrix]
            return {"ok": True, "kind": "matrix", "preview_kind": "matrix", "preview_value": "",
                    "expr": intent.raw, "rhs": "", "relation": "", "normalized": str(mat_rows),
                    "latex": intent.raw, "shape": [len(mat_rows), len(mat_rows[0])], "assumptions": [], "diagnostics": []}
        raw_left = intent.lhs if intent.kind == "relation" else intent.raw
        raw_right = intent.rhs if intent.kind == "relation" else ""
        active_rel = intent.relation if intent.kind == "relation" else relation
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
                    normalized = f"{l_expr} {active_rel} {r_expr}"
                    rel_tex = {
                        "==": "=",
                        "<=": r"\le",
                        ">=": r"\ge",
                        "<": "<",
                        ">": ">",
                        "antiderivative": r"\xmapsto{\int}",
                    }.get(active_rel, active_rel)
                    latex = f"{sympy.latex(l_expr)} {rel_tex} {sympy.latex(r_expr)}"
                else:
                    normalized = str(l_expr)
                    latex = sympy.latex(l_expr)
                    if isinstance(l_expr, sympy.Expr) and l_expr.atoms(sympy.Integral):
                        preview_kind = "integral"
                    elif len(left_text) <= 256:
                        preview_value = _safe_preview_value(l_expr)
            except Exception:
                normalized = f"{left_text} {active_rel} {right_text}".strip() if right_text else left_text
        return {
            "ok": ok,
            "kind": "claim" if right_text else "eval",
            "preview_kind": preview_kind,
            "preview_value": preview_value,
            "expr": left_text,
            "rhs": right_text,
            "relation": active_rel,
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
        timeout_s: float | None = None,
        record: bool = True,
    ) -> dict[str, Any]:
        """Smart deterministic fast-path accepting MathLive LaTeX or ASCII math (matrix, claim, calculus, eval, plot)."""
        raw = (latex or ascii or expr).strip()
        intent = parse_input(raw, mode=mode)
        if intent.kind == "empty":
            return _quick_error_payload(
                kind="eval",
                code="empty_input",
                message="Expression is empty.",
                parsed_input=intent,
            )
        parsed_assumptions = _parse_assumptions(assumptions)
        input_latex = latex.strip() or intent.raw

        if intent.kind in ("cas", "plot"):
            cas_args = list(intent.args)
            if intent.kind == "plot":
                plot_exprs = [latex_to_compute(a) for a in cas_args]
                res = self._python.quick_plot(plot_exprs, assumptions=parsed_assumptions, timeout_s=timeout_s)
            else:
                res = self._python.quick_cas(intent.command, cas_args, assumptions=parsed_assumptions, timeout_s=timeout_s)
            if record:
                rid = self.library.record_receipt(
                    kind="quick",
                    request={"latex": latex, "ascii": ascii, "expr": expr, "command": intent.command, "args": cas_args},
                    result=res,
                )
                res = res.model_copy(update={"receipt_id": rid})
            run_details = res.runs[0].details if res.runs else {}
            return quick_payload(res, intent, str(run_details.get("numeric") or ""), input_latex=input_latex)

        if intent.kind == "matrix":
            if intent.matrix is None:
                return _quick_error_payload(
                    kind="matrix",
                    code="matrix_input",
                    message="Could not parse matrix syntax.",
                    parsed_input=intent,
                    input_latex=input_latex,
                    normalized=intent.raw,
                )
            res = self.analyze_matrix([list(row) for row in intent.matrix], timeout_s=timeout_s, record=record)
            return quick_payload(res, intent, "", input_latex=res.latex or input_latex)

        if intent.kind == "relation":
            lhs_norm = latex_to_compute(intent.lhs)
            rhs_norm = latex_to_compute(intent.rhs)
            res = self.verify_claim(
                lhs_norm,
                rhs_norm,
                relation=intent.relation,
                assumptions=parsed_assumptions,
                variable=variable,
                timeout_s=timeout_s,
                record=record,
            )
            return quick_payload(res, intent, "", input_latex=input_latex)

        norm = latex_to_compute(intent.raw)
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
        in_tex = latex.strip() or str(run_details.get("input_latex") or intent.raw)
        return quick_payload(res, intent, numeric, input_latex=in_tex)

    def close(self) -> None:
        """Cleanly terminate all lazy engine workers and close the local SQLite library."""
        for component in (self.jobs, self._python, self._sage, self._julia, self._octave, self._lean, self.library):
            try:
                component.close()
            except Exception:
                pass

    def status(self, *, probe: bool = False) -> dict[str, Any]:
        """Return availability and version telemetry across all math engines and library.

        Passive by default (``probe=False``): never spawns ``lean --version`` or starts a warm
        background thread on a cold cache. Pass ``probe=True`` to run an explicit Lean version probe.
        """
        snapshot = self.jobs.snapshot()
        states = snapshot["engines"]
        status = {
            "python": {
                "available": True,
                "sympy": sympy.__version__,
                "numpy": numpy.__version__,
                "scipy": scipy.__version__,
                "mpmath": mpmath.__version__,
            },
            "sage": self._sage.status(),
            "julia": self._julia.status(),
            "octave": self._octave.status(),
            "lean": self._lean.status(probe=probe),
        }
        for name, info in status.items():
            runtime = states["lean4" if name == "lean" else name]
            info.update(runtime=runtime, running=runtime["running"])
        return {"ok": True, **status, **snapshot, "library": self.library.stats()}

    def runtime_states(self) -> dict[str, dict[str, Any]]:
        """Report process telemetry only; do not inspect toolchains or SQLite."""
        return {"python": self._python.runtime_status(), "sage": self._sage.runtime_status(),
                "julia": self._julia.runtime_status(), "octave": self._octave.runtime_status(),
                "lean4": self._lean.runtime_status()}

    def job_engine(self, operation: str, args: Mapping[str, Any]) -> str:
        """Resolve the queue for a library job from its declared or stored artifact engine."""
        if operation == "library_register":
            engine = args["engine"]
        elif artifact_id := args.get("artifact_id"):
            entry = self.library.get_artifact(artifact_id.strip())
            engine = entry["spec"]["engine"] if entry is not None else "library"
        else:
            engine = "library"
        return "lean4" if engine == "lean" else engine

    def evaluate(
        self,
        code: str,
        *,
        inputs: Mapping[str, Any] | None = None,
        timeout_s: float | None = None,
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
                mark_typed(code, run)
                if run.ok
                else [DiagnosticNote(severity="error", code="eval_error", message=run.error or "Evaluation failed.")]
            ),
        )
        result = _judged(result)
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
        timeout_s: float | None = None,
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
        timeout_s: float | None = None,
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
        timeout_s: float | None = None,
        record: bool = True,
    ) -> ComputeResult:
        """Execute SageMath code via the on-demand brew Sage worker with isolated namespaces."""
        run = self._sage.eval_sage(code, preparse=preparse, inputs=inputs, timeout_s=timeout_s)
        request = {"code": code, "preparse": preparse, "inputs": dict(inputs or {})}
        return self._code_result("sage", code, run, request, record=record)

    def run_julia(
        self, code: str, *, inputs: Mapping[str, Any] | None = None, timeout_s: float | None = None, record: bool = True,
    ) -> ComputeResult:
        """Execute Julia code with JuMP and the managed solvers, reporting each solved model's status."""
        run = self._julia.eval_julia(code, inputs=inputs, timeout_s=timeout_s)
        return self._code_result("julia", code, run, {"code": code, "inputs": dict(inputs or {})}, record=record)

    def run_octave(
        self, code: str, *, inputs: Mapping[str, Any] | None = None, timeout_s: float | None = None, save_plots: bool = True,
        record: bool = True,
    ) -> ComputeResult:
        """Execute a GNU Octave script in a fresh process and save its open figures."""
        run = self._octave.eval_octave(code, inputs=inputs, timeout_s=timeout_s,
                                       artifact_dir=self.outputs_dir if save_plots else None)
        return self._code_result("octave", code, run, {"code": code, "inputs": dict(inputs or {})}, record=record)

    def _code_result(self, kind: str, code: str, run: EngineRun, request: dict[str, Any], *, record: bool) -> ComputeResult:
        result = _judged(ComputeResult(
            ok=run.ok,
            kind=kind,
            normalized=run.result,
            latex=run.latex,
            runs=[run],
            agreement="single_engine" if run.ok else "failed",
            artifacts=[str(p) for p in run.details.get("artifacts") or ()],
            diagnostics=_run_notes(kind, code, run, f"{kind}_error"),
        ))
        if record:
            rid = self.library.record_receipt(kind=kind, request=request, result=result)
            result = result.model_copy(update={"receipt_id": rid})
        return result

    def lean_verify(
        self,
        code: str,
        *,
        goal: str = "",
        timeout_s: float | None = None,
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

    def _call_artifact(self, spec: ComputeArtifactSpec, inputs: Mapping[str, Any] | None, *, timeout_s: float | None,
                       artifact_dir: Path | None = None) -> EngineRun:
        script = _artifact_call_script(spec)
        match spec.engine:
            case "python":
                return self._python.eval_code(script, inputs=inputs, timeout_s=timeout_s, artifact_dir=artifact_dir)
            case "sage":
                return self._sage.eval_sage(script, preparse=True, inputs=inputs, timeout_s=timeout_s)
            case "julia":
                return self._julia.eval_julia(script, inputs=inputs, timeout_s=timeout_s)
            case "octave":
                return self._octave.eval_octave(script, inputs=inputs, timeout_s=timeout_s, artifact_dir=artifact_dir)
        raise ValueError(f"Engine {spec.engine!r} does not run an entrypoint.")

    def _run_artifact_cases(self, spec: ComputeArtifactSpec, *, timeout_s: float | None) -> dict[str, Any]:
        case_results: list[dict[str, Any]] = []
        engine_version = ""
        all_passed = True

        if spec.engine == "lean":
            lean_res = self._lean.verify(spec.code, timeout_s=timeout_s)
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
            for idx, case in enumerate(spec.cases):
                run = self._call_artifact(spec, case.inputs, timeout_s=timeout_s)
                engine_version = engine_version or run.engine_version
                if case.expect_error:
                    passed = not run.ok
                else:
                    # Julia and Octave print values in their own syntax; compare the decoded value.
                    value = run.details.get("value", None) if spec.engine in ("julia", "octave") else _MISSING
                    passed = run.ok and _case_matches(run.result, case.expected, case.tol, value)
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
            lean_res = self._lean.verify(spec.lean_code, timeout_s=timeout_s)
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

    def records(self, *, kind: str = "", artifact_id: str = "", limit: int = 50) -> list[ReceiptRecord]:
        """Newest saved computations first, optionally of one kind or from one piece of saved code."""
        return [_marked(record) for record in self.library.list_receipts(kind=kind, artifact_id=artifact_id, limit=limit)]

    def record(self, receipt_id: str) -> ReceiptRecord | None:
        """One saved computation, or ``None`` for an unknown ID."""
        record = self.library.get_receipt(receipt_id)
        return None if record is None else _marked(record)

    def library_search(
        self,
        query: str = "",
        *,
        category: str = "",
        engine: str = "",
        tag: str = "",
        limit: int = 20,
    ) -> dict[str, Any]:
        """Search the saved code in the local ComputeLibrary."""
        items = self.library.search_artifacts(query, category=category, engine=engine, tag=tag, limit=limit)
        return {"ok": True, "count": len(items), "artifacts": items}

    def library_register(
        self,
        spec: ComputeArtifactSpec | Mapping[str, Any],
        *,
        run_cases: bool = True,
        require_verified: bool = True,
        overwrite: bool = True,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Validate, optionally regression-test, and save code for reuse."""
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
        if (job := current_job.get()) is not None:
            job.budget(None)
        stored = self.library.register_artifact(validated, verification=verification, overwrite=overwrite)
        return {"ok": True, "registered": True, "artifact": stored, "verification": verification}

    def library_call(
        self,
        artifact_id: str,
        inputs: Mapping[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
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
            lean_res = self._lean.verify(spec.code, timeout_s=timeout_s)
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
            run = self._call_artifact(spec, inputs, timeout_s=timeout_s, artifact_dir=self.outputs_dir)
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
                diagnostics=_run_notes(spec.engine, spec.code, run, "artifact_execution_error"),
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

    def library_verify(self, artifact_id: str = "", *, timeout_s: float | None = None) -> dict[str, Any]:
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



__all__ = ["ComputeService", "quick_payload"]
