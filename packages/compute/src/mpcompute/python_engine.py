"""Isolated Python execution and independent symbolic/numeric math checks."""

from __future__ import annotations

import ast
import json
import math
import operator
import os
import re
import selectors
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import sympy as sp
from sympy.core.function import AppliedUndef
from sympy.parsing.sympy_parser import auto_number, parse_expr, rationalize

from mpcore import process as _process_helpers
from mpcore.process import ResidentChild, ResidentProcess, _validate_positive_timeout

from .jobs import current_job

from .latex import build_graph_spec, latex_to_compute, parse_latex_matrix, split_top_level_relation
from .models import Assumption, ComputeResult, Counterexample, DiagnosticNote, EngineRun

_MATRIX_DOMAINS = {"matrix_real", "matrix_complex", "symmetric", "hermitian", "invertible"}
_SCALAR_DOMAINS = {"real", "complex", "positive", "nonnegative", "integer", "natural"}
_SYMBOL_PROPERTIES = {
    "real": {"real": True}, "complex": {"complex": True}, "positive": {"positive": True},
    "nonnegative": {"nonnegative": True}, "integer": {"integer": True},
    "natural": {"integer": True, "nonnegative": True},
}
_CONSTANTS = {name: getattr(sp, name) for name in ("pi", "E", "I", "oo", "EulerGamma", "Catalan")}
_FUNCTIONS = {name: getattr(sp, name) for name in (
    "sin", "cos", "tan", "cot", "sec", "csc", "asin", "acos", "atan", "atan2",
    "sinh", "cosh", "tanh", "asinh", "acosh", "atanh", "exp", "log", "sqrt",
    "Abs", "sign", "re", "im", "conjugate", "floor", "ceiling", "Min", "Max",
    "factorial", "binomial", "gamma", "erf", "erfi", "zeta",
    "Sum", "Product", "Integral", "Derivative", "Limit", "diff", "Eq", "Ne", "Piecewise", "And", "Or",
)}
_FUNCTIONS.update(ln=sp.log, log2=lambda x: sp.log(x, 2), log10=lambda x: sp.log(x, 10))
_PARSE_GLOBALS = {name: getattr(sp, name) for name in (
    "Integer", "Float", "Rational", "Add", "Mul", "Pow", "Eq", "Ne", "Lt", "Le", "Gt", "Ge",
)} | {"__builtins__": {"isinstance": isinstance}}  # Required by SymPy's unevaluated division transform.
_OPERATORS = {
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod, ast.UAdd, ast.USub,
    ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
}
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}\Z")
_ORDER = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}


def _math_tree(expr: str) -> ast.Expression:
    """Restrict the source language before handing it to SymPy's eval-based parser."""
    if len(expr) > 16_384:
        raise ValueError("Math expression is too long.")
    return ast.parse(expr.strip().replace("^", "**"), mode="eval")


def _read_math(expr: str, domains: Mapping[str, str], *, values: Mapping[str, Any] | None = None,
               evaluate: bool = False) -> tuple[Any, ast.Expression]:
    tree = _math_tree(expr)
    nodes = list(ast.walk(tree))
    if len(nodes) > 1024:
        raise ValueError("Math expression is too complex.")
    calls = {}
    for node in nodes:
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.keywords:
                raise ValueError("Use direct mathematical function calls without keyword arguments.")
            name = node.func.id
            if name == "Commutator" and evaluate:
                calls[name] = lambda a, b: a*b - b*a
            else:
                calls[name] = _FUNCTIONS[name] if name in _FUNCTIONS else sp.Function(name)
        elif isinstance(node, ast.Name):
            if not _NAME.fullmatch(node.id):
                raise ValueError(f"Invalid mathematical name: {node.id!r}.")
        elif isinstance(node, ast.Constant):
            if type(node.value) not in {int, float, complex, bool}:
                raise ValueError("Only numeric and Boolean literals are supported in math expressions.")
        elif isinstance(node, ast.Compare):
            if len(node.ops) != 1:
                raise ValueError("Use one comparison at a time.")
        elif type(node) not in {ast.Expression, ast.Load, ast.Tuple, ast.List, ast.BinOp, ast.UnaryOp, *_OPERATORS}:
            raise ValueError(f"Unsupported math syntax: {type(node).__name__}.")
    names = {node.id for node in nodes if isinstance(node, ast.Name)}
    call_heads = {id(node.func) for node in nodes if isinstance(node, ast.Call)}
    variables = {node.id for node in nodes if isinstance(node, ast.Name) and id(node) not in call_heads}
    # Parser-generated constructor names must not be shadowed by source symbols.
    if names & (_PARSE_GLOBALS.keys() - {"Eq", "Ne"}) or {"Eq", "Ne"} & variables:
        raise ValueError("A mathematical name conflicts with a reserved constructor.")
    if variables & calls.keys():
        raise ValueError("A mathematical name cannot be both a variable and a function.")
    local = dict(calls)
    for name in variables:
        if values is not None and name in values:
            local[name] = values[name]
        elif name in _CONSTANTS and (name not in domains or domains[name] == "unknown"):
            local[name] = _CONSTANTS[name]
        else:
            local[name] = sp.Symbol(name, **_SYMBOL_PROPERTIES.get(domains.get(name, ""), {}))
    value = parse_expr(ast.unparse(tree), local_dict=local, global_dict=dict(_PARSE_GLOBALS),
                       transformations=(auto_number, rationalize), evaluate=evaluate)
    return value, tree


def _call_is(node: ast.AST, *names: str) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in names


def _names(node: ast.AST) -> set[str]:
    return {part.id for part in ast.walk(node) if isinstance(part, ast.Name)}


def _matrix_candidates(tree: ast.AST, domains: Mapping[str, str], symbols: set[str]) -> set[str]:
    names = symbols & {name for name, domain in domains.items() if domain in _MATRIX_DOMAINS}
    for node in ast.walk(tree):
        if _call_is(node, "exp", "Commutator") or isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
            names.update(name for name in _names(node) & symbols if len(name) == 1 and name.isupper()
                         and domains.get(name) not in _SCALAR_DOMAINS)
    return names


def _square(node: ast.AST) -> bool:
    return (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow)
            and isinstance(node.right, ast.Constant) and node.right.value == 2)


def _half(node: ast.AST) -> bool:
    return (isinstance(node, ast.Constant) and node.value == 0.5 or
            isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)
            and isinstance(node.left, ast.Constant) and node.left.value == 1
            and isinstance(node.right, ast.Constant) and node.right.value == 2)


def inspect_expression(expr: str, assumptions: Sequence[Assumption] = ()) -> tuple[list[Assumption], list[DiagnosticNote]]:
    """Return explicit/inferred domains and input warnings without executing user code."""
    merged = list(assumptions)
    domains = {item.name: item.domain for item in merged}
    try:
        value, tree = _read_math(expr, domains)
        if not isinstance(value, (sp.Expr, sp.logic.boolalg.Boolean, bool)):
            raise ValueError("Expected a single mathematical expression.")
        symbols = {symbol.name for symbol in getattr(value, "free_symbols", ())}
    except (TypeError, ValueError, SyntaxError, AttributeError, ArithmeticError, RecursionError) as exc:
        return merged, [DiagnosticNote(severity="error", code="unparsed_syntax",
                                      message=f"Cannot parse expression: {exc}")]
    merged.extend(Assumption(name=name, inferred=True) for name in sorted(symbols - domains.keys()))
    notes = []
    if any(_call_is(node, "log") and len(node.args) == 1 for node in ast.walk(tree)):
        notes.append(DiagnosticNote(severity="warning", code="log_base_ambiguity",
                                    message="SymPy interprets log(x) as the natural logarithm (ln), not log10 or log2.",
                                    suggestion="Specify the base explicitly with log(x, base)."))
    if any(domains.get(name, "unknown") == "unknown" for name in _matrix_candidates(tree, domains, symbols)):
        notes.append(DiagnosticNote(severity="warning", code="noncommutative_ambiguity",
                                    message="This identity can differ for scalars and non-commuting matrices.",
                                    suggestion="Declare whether the uppercase symbols are scalars or matrices."))
    for node in ast.walk(tree):
        sensitive = None
        if _call_is(node, "sqrt") and len(node.args) == 1 and _square(node.args[0]):
            sensitive = node.args[0].left
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow) and _square(node.left) and _half(node.right):
            sensitive = node.left.left
        elif _call_is(node, "log", "ln", "log2", "log10") and node.args:
            arg = node.args[0]
            if isinstance(arg, ast.BinOp) and isinstance(arg.op, (ast.Mult, ast.Pow)):
                sensitive = arg
        if sensitive is not None and any(domains.get(name) != "positive" for name in _names(sensitive) & symbols):
            notes.append(DiagnosticNote(severity="warning", code="branch_cut_assumption",
                                        message="This expression can depend on sign or on the principal complex branch.",
                                        suggestion="State the sign and domain assumptions before applying an identity."))
            break
    return merged, notes


# Shared by both interpreters. The protocol has its own file descriptor; a job's
# ordinary prints cannot be mistaken for a response. This is not a security sandbox.
_EVAL_SCRIPT = '''
import ast
import contextlib
import io
import json
import os
import sys
import time


class CappedOutput(io.StringIO):
    truncated = False

    def __init__(self, live):
        super().__init__()
        self.live = live

    def write(self, text):
        remaining = max(0, 262144 - self.tell())
        if len(text) > remaining:
            self.truncated = True
        super().write(text[:remaining])
        if self.live and text:
            for offset in range(0, len(text), 16384):
                self.live.write(json.dumps({"_stream": text[offset:offset + 16384]}) + "\\n")
            self.live.flush()
        return len(text)


def evaluate_code(code, ns):
    tree = ast.parse(code, filename="<compute>")
    name = "<last expression>"
    if tree.body and isinstance(tree.body[-1], ast.Expr):
        tail = tree.body[-1]
        target = ast.copy_location(ast.Name(id=name, ctx=ast.Store()), tail)
        tree.body[-1] = ast.copy_location(ast.Assign(targets=[target], value=tail.value), tail)
    exec(compile(tree, "<compute>", "exec"), ns)
    return ns.get("result", ns.get(name))


def run_worker(dispatch, version):
    with os.fdopen(os.dup(0), "r", encoding="utf-8") as incoming, \\
            os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1) as outgoing, \\
            open(os.devnull, "r+b") as null:
        os.dup2(null.fileno(), 0)
        os.dup2(null.fileno(), 1)
        sys.stdin = io.StringIO()
        for line in incoming:
            start = time.monotonic()
            output = CappedOutput(None)
            try:
                with contextlib.redirect_stdout(output):
                    request = json.loads(line)
                    if request.pop("_live_output", False):
                        output.live = outgoing
                    response = dispatch(request)
                response.setdefault("ok", True)
            except Exception as exc:
                response = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            response.update(engine_version=version, stdout=output.getvalue(),
                            elapsed_ms=int((time.monotonic() - start)*1000))
            if output.truncated:
                response.setdefault("details", {})["stdout_truncated"] = True
            outgoing.write(json.dumps(response, allow_nan=False) + "\\n")
'''

_MAX_FRAME = 8 * 1024 * 1024


class _JsonLineWorker:
    """One lazy, lock-serialized NDJSON worker backed by ``mpcore.process.ResidentProcess``."""

    def __init__(self, engine: str, idle_timeout_s: float):
        self._engine = engine
        self._idle_timeout = _validate_positive_timeout(idle_timeout_s, "idle_timeout_s")
        self._resident = ResidentProcess(idle_seconds=self._idle_timeout, stderr_limit=4096, grace=0.2)

    @property
    def _process(self) -> Any:
        """Return the currently owned subprocess handle, if any, without spawning."""
        with self._resident._lock:
            child = self._resident._child
            return None if child is None else child.process

    def runtime_status(self) -> dict[str, Any]:
        """Observe resident runtime independently of exchanges or engine discovery."""
        status = self._resident.status()
        status["stderr_tail"] = status["stderr_tail"].decode(errors="replace")
        return status

    def status(self) -> dict[str, Any]:
        """Report worker runtime without launching an exchange."""
        return self.runtime_status()

    def is_running(self) -> bool:
        """Observe whether the resident worker is alive without starting it."""
        return bool(self._resident.status()["running"])

    @staticmethod
    def _transfer(child: ResidentChild, payload: bytes, deadline: float, on_poll=None) -> dict[str, Any]:
        proc = child.process
        assert proc.stdin is not None and proc.stdout is not None
        stdin_fd = proc.stdin.fileno()
        stdout_fd = proc.stdout.fileno()
        os.set_blocking(stdin_fd, False)
        os.set_blocking(stdout_fd, False)
        view = memoryview(payload)
        pos = 0
        reply = bytearray()
        with selectors.DefaultSelector() as sel:
            sel.register(stdout_fd, selectors.EVENT_READ, "stdout")
            if pos < len(view):
                sel.register(stdin_fd, selectors.EVENT_WRITE, "stdin")
            while True:
                child.check_canceled()
                if on_poll is not None:
                    on_poll()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                events = sel.select(timeout=min(remaining, 0.1))
                if not events and not _process_helpers._leader_is_running(proc):
                    raise EOFError("Worker exited without a response.")
                for key, _ in events:
                    if key.data == "stdin":
                        try:
                            pos += os.write(stdin_fd, view[pos:pos + 65_536])
                        except BlockingIOError:
                            continue
                        if pos >= len(view):
                            sel.unregister(stdin_fd)
                    else:
                        try:
                            chunk = os.read(stdout_fd, 65_536)
                        except BlockingIOError:
                            continue
                        if not chunk:
                            raise EOFError("Worker exited without a response.")
                        reply.extend(chunk)
                        while (end := reply.find(b"\n")) >= 0:
                            if end > _MAX_FRAME:
                                raise ValueError("Worker response exceeds the size limit.")
                            frame = json.loads(reply[:end])
                            del reply[:end + 1]
                            if "_stream" in frame:
                                child.emit_output(frame["_stream"])
                                continue
                            if on_poll is not None:
                                on_poll()
                            return frame
                        if len(reply) > _MAX_FRAME:
                            raise ValueError("Worker response exceeds the size limit.")

    def _request(self, argv: Sequence[str], request: Mapping[str, Any], *, timeout_s: float | None,
                 env: Mapping[str, str] | None = None, key: Any = None, on_poll=None) -> EngineRun:
        job = current_job.get()
        timeout = job.budget(timeout_s) if job is not None else timeout_s
        deadline = (time.monotonic() + _validate_positive_timeout(timeout, "timeout_s")
                    if timeout is not None else float("inf"))
        if job is not None and self._engine != "julia":
            request = {**request, "_live_output": True}
        try:
            payload = (json.dumps(request, allow_nan=False) + "\n").encode()
            if len(payload) > _MAX_FRAME:
                raise ValueError("Worker request exceeds the size limit.")
        except (TypeError, ValueError) as exc:
            return EngineRun(engine=self._engine, ok=False, error=f"Invalid worker request: {exc}")
        child_ref: list[ResidentChild] = []

        def exchange(child: ResidentChild, exchange_deadline: float) -> EngineRun:
            child_ref.append(child)
            response = self._transfer(child, payload, exchange_deadline, on_poll)
            return EngineRun(engine=self._engine, **response)

        try:
            return self._resident.use(
                tuple(argv) if key is None else key,
                argv,
                env,
                deadline,
                exchange,
                **(dict(cancel_event=job.cancel_event, on_output=job.on_output, job_id=job.job_id,
                        phase="executing", on_state=job.on_state) if job is not None else {}),
            )
        except TimeoutError as exc:
            if timeout is None:
                return EngineRun(engine=self._engine, ok=False, error=str(exc))
            if "ownership" in str(exc):
                return EngineRun(engine=self._engine, ok=False, error=f"Timed out waiting for worker ({timeout:g}s).")
            return EngineRun(engine=self._engine, ok=False, error=f"Worker timed out after {timeout:g}s.")
        except (OSError, EOFError, TypeError, ValueError) as exc:
            tail = child_ref[0].stderr_tail if child_ref else b""
            context = tail.decode(errors="replace").strip()
            rc = child_ref[0].process.returncode if child_ref else None
            exit_status = f" (exit code {rc})" if rc is not None and isinstance(exc, (EOFError, OSError)) else ""
            return EngineRun(engine=self._engine, ok=False, error=f"{exc}{exit_status}\n{context}".strip())

    def close(self) -> None:
        """Terminate and reap the current worker; the next call can start another."""
        self._resident.close()


def _eval_python(request: dict[str, Any], evaluate_code: Any) -> dict[str, Any]:
    from decimal import Decimal
    from fractions import Fraction

    import mpmath
    import numpy
    import scipy

    ns = dict(sympy=sp, sp=sp, np=numpy, numpy=numpy, scipy=scipy, mpmath=mpmath, math=math,
              Fraction=Fraction, Decimal=Decimal, inputs=request.get("inputs") or {})
    # Import pyplot only for plotting jobs, or if matplotlib was used before.
    if "matplotlib.pyplot" in sys.modules:
        sys.modules["matplotlib.pyplot"].close("all")
    try:
        value = evaluate_code(request["code"], ns)
        paths: list[str] = []
        if (directory := request.get("artifact_dir")) and "matplotlib.pyplot" in sys.modules:
            plt = sys.modules["matplotlib.pyplot"]
            root = Path(directory)
            root.mkdir(parents=True, exist_ok=True)
            for number in plt.get_fignums():
                for index in range(1, 10_001):
                    suffix = "" if index == 1 else f"-{index}"
                    path = root / f"figure-{number}{suffix}.png"
                    try:
                        handle = path.open("xb")
                    except FileExistsError:
                        continue
                    try:
                        with handle:
                            plt.figure(number).savefig(handle, format="png")
                    except BaseException:
                        path.unlink(missing_ok=True)
                        raise
                    paths.append(str(path))
                    break
                else:
                    raise OSError("No unused plot filename is available.")
        return dict(result=repr(value), latex=sp.latex(value) if value is not None else "",
                    details={"artifacts": paths})
    finally:
        if "matplotlib.pyplot" in sys.modules:
            sys.modules["matplotlib.pyplot"].close("all")


def _parts(left: Any, right: Any, kind: str, relation: str, variable: str) -> tuple[Any, Any]:
    if kind == "ode":
        if isinstance(left, sp.Equality):
            left = left.lhs - left.rhs
        functions = left.atoms(AppliedUndef)
        if not functions or any(len(fn.args) != 1 for fn in functions) or len({fn.func for fn in functions}) != 1:
            raise ValueError("Expected an ODE with one dependent function, such as y(x).")
        derivatives = {symbol for derivative in left.atoms(sp.Derivative) for symbol in derivative.variables}
        candidates = derivatives or {fn.args[0] for fn in functions if isinstance(fn.args[0], sp.Symbol)}
        if len(candidates) != 1:
            raise ValueError("Expected one independent variable (not a partial differential equation).")
    else:
        candidates = getattr(left, "free_symbols", set()) | getattr(right, "free_symbols", set())
    if kind not in {"ode", "antiderivative"} and relation != "antiderivative":
        return left, right
    by_name = {symbol.name: symbol for symbol in candidates if isinstance(symbol, sp.Symbol)}
    if variable:
        var = by_name.get(variable, sp.Symbol(variable))
    elif "x" in by_name:
        var = by_name["x"]
    elif len(by_name) == 1:
        var = next(iter(by_name.values()))
    elif not by_name:
        var = sp.Symbol("x")
    else:
        raise ValueError("Specify the independent variable.")
    if kind == "ode":
        if var not in candidates:
            raise ValueError("The independent variable does not match the ODE.")
        if isinstance(right, sp.Equality):
            if right.lhs in functions:
                right = right.rhs
            elif right.rhs in functions:
                right = right.lhs
            else:
                raise ValueError("The candidate must isolate the ODE's dependent function.")
        if not isinstance(right, sp.Expr):
            raise ValueError("Expected an arithmetic expression for the ODE candidate.")
        replacement = {fn: right.xreplace({var: fn.args[0]}) for fn in functions}
        return left.xreplace(replacement).doit(), sp.S.Zero
    return left, sp.diff(right, var)


def _scalar_samples(symbols: Sequence[sp.Symbol], domains: Mapping[str, str], discrete: set[sp.Symbol], *,
                    order: bool, mp: Any):
    # Strings preserve precision when converted under mpmath's 50-digit context.
    groups = (
        ("negative_real", (-2, -1, -3, "-0.5")), ("positive_real", (1, 2, 3, "0.5")),
        ("boundary", (0, "1e-20", "-1e-20", 1)),
        ("irrational_real", (mp.sqrt(2), -mp.sqrt(3), +mp.pi, -mp.e)),
        ("complex", (mp.mpc(1, 2), mp.mpc(-2, 1), mp.mpc(-1, -2), mp.mpc(2, -1))),
    )
    if not symbols:
        yield "constant", ()
        return
    seen = set()
    if discrete:
        groups = (groups[1], groups[2], groups[0], *groups[3:])
    for category, points in groups:
        pools = []
        for symbol in symbols:
            domain = domains.get(symbol.name, "unknown")
            values = tuple(mp.mpf(p) if isinstance(p, str) else p for p in points)
            if domain in {"positive", "nonnegative", "integer", "natural", "real"} or symbol in discrete or order:
                values = tuple(p for p in values if not mp.im(p))
            if domain == "positive":
                values = tuple(p for p in values if p > 0)
            if domain in {"nonnegative", "natural"}:
                values = tuple(p for p in values if p >= 0)
            if domain in {"integer", "natural"} or symbol in discrete:
                values = tuple(int(p) for p in values if p == int(p))
            pools.append(values or (1, 2, 3))
        for index in range(8):
            # Test both same-offset and staggered assignments rather than only a diagonal.
            assignment = tuple(pool[(index//2 + (j if index % 2 else 0)) % len(pool)] for j, pool in enumerate(pools))
            if assignment not in seen:
                seen.add(assignment)
                yield category, assignment


def _numeric_probe(left: sp.Expr, right: sp.Expr, symbols: Sequence[sp.Symbol], domains: Mapping[str, str],
                   relation: str) -> tuple[Counterexample | None, int]:
    import mpmath as mp

    discrete = {symbol for expr in (left, right) for series in expr.atoms(sp.Sum, sp.Product)
                for bound in series.limits for part in bound[1:] for symbol in part.free_symbols}
    # Python range semantics in lambdified sums differ from SymPy's oriented
    # finite sums when the upper bound precedes the lower bound.
    evaluate = None
    # Undefined functions are symbolic names, not executable Python globals.
    if not any(expr.has(sp.Sum, sp.Product, AppliedUndef) for expr in (left, right)):
        try:
            evaluate = sp.lambdify(symbols, (left, right), modules="mpmath", dummify=True)
        except (TypeError, ValueError, NotImplementedError, SyntaxError):
            evaluate = None
    checked = 0
    with mp.workdps(50):
        tolerance = mp.mpf("1e-40")
        for category, point in _scalar_samples(symbols, domains, discrete, order=relation in _ORDER, mp=mp):
            try:
                if evaluate is None:
                    raise ValueError("No mpmath translation.")
                a, b = (mp.mpmathify(v) for v in evaluate(*point))
            except (TypeError, ValueError, ArithmeticError, NameError, NotImplementedError):
                try:
                    assignment = {
                        symbol: sp.Rational(str(mp.re(v))) + sp.I * sp.Rational(str(mp.im(v))) for symbol, v in zip(symbols, point)
                    }
                    values = [expr.subs(assignment, simultaneous=True).doit().evalf(55) for expr in (left, right)]
                    a, b = [mp.mpc(str(v.as_real_imag()[0]), str(v.as_real_imag()[1])) for v in values]
                except (TypeError, ValueError, ArithmeticError, NotImplementedError):
                    continue
            if not mp.isfinite(a) or not mp.isfinite(b) or relation in _ORDER and (mp.im(a) or mp.im(b)):
                continue
            checked += 1
            diff = a - b
            threshold = tolerance * max(1, abs(a), abs(b))
            if relation in _ORDER:
                # Near equality alone cannot refute a strict inequality: confirm exact sampled ties.
                if abs(diff) <= threshold:
                    if relation not in {"<", ">"} or diff or a != b:
                        continue
                    substitutions = dict(zip(symbols, (sp.Rational(str(v)) for v in point)))
                    if sp.simplify((left - right).subs(substitutions).doit()) != 0:
                        continue
                elif _ORDER[relation](mp.re(a), mp.re(b)):
                    continue
            elif abs(diff) <= threshold:
                continue
            if category == "complex" and not any(mp.im(p) for p in point):
                category = "real"
            return Counterexample(domain=category, assignment={s.name: str(p) for s, p in zip(symbols, point)},
                                  lhs=mp.nstr(a, 30), rhs=mp.nstr(b, 30), difference=mp.nstr(diff, 30)), checked
    return None, checked


def _matrix_probe(lhs: str, rhs: str, names: set[str], assumptions: Sequence[Assumption],
                  symbols: set[str]) -> tuple[Counterexample | None, int]:
    by_name = {item.name: item for item in assumptions}
    domains = {name: item.domain for name, item in by_name.items()}
    if any(by_name[name].shape not in {None, (2, 2)} for name in names if name in by_name):
        return None, 0
    basis = (
        ((0, 1), (0, 0)), ((0, 0), (1, 0)), ((1, 2), (3, 5)), ((2, 0), (0, 1)),
    )
    checked = 0
    for offset in range(len(basis)):
        assignment: dict[str, Any] = {name: sp.Integer(2) for name in symbols - names}
        for index, name in enumerate(sorted(names)):
            value = sp.ImmutableMatrix(basis[(index + offset) % len(basis)])
            domain = domains.get(name)
            if domain == "symmetric":
                value = value + value.T + index * sp.eye(2)
                if index % 2:
                    value += sp.diag(1, 2)
            elif domain == "hermitian":
                value = value + value.H + sp.diag(index + 1, 1)
                if index % 2:
                    value += sp.ImmutableMatrix([[0, sp.I], [-sp.I, 0]])
            elif domain == "invertible" and value.det() == 0:
                value += sp.eye(2)
            assignment[name] = value
        try:
            a, _ = _read_math(lhs, domains, values=assignment, evaluate=True)
            b, _ = _read_math(rhs, domains, values=assignment, evaluate=True)
            if not (isinstance(a, sp.MatrixBase) and isinstance(b, sp.MatrixBase)):
                if isinstance(a, sp.MatrixBase) and b == 0:
                    b = sp.zeros(*a.shape)
                elif isinstance(b, sp.MatrixBase) and a == 0:
                    a = sp.zeros(*b.shape)
                else:
                    continue
            diff = (a - b).evalf(50)
            magnitude = max(abs(complex(entry)) for entry in diff)
        except (TypeError, ValueError, ArithmeticError, AttributeError, NotImplementedError):
            continue
        checked += 1
        if magnitude > 1e-35:
            return Counterexample(domain="matrix", assignment={name: str(val) for name, val in assignment.items()},
                                  lhs=str(a), rhs=str(b), difference=str(diff),
                                  note="Evaluated on concrete 2-by-2 matrices."), checked
    return None, checked


def _verify(request: dict[str, Any]) -> ComputeResult:
    lhs, rhs = request["lhs"], request["rhs"]
    kind, relation = request["kind"], request["relation"]
    supplied = [Assumption.model_validate(item) for item in request["assumptions"]]
    left_domains, left_notes = inspect_expression(lhs, supplied)
    right_domains, right_notes = inspect_expression(rhs, supplied)
    assumptions = list({item.name: item for item in (*left_domains, *right_domains)}.values())
    diagnostics = list({(note.code, note.message): note for note in (*left_notes, *right_notes)}.values())
    result = ComputeResult(ok=False, kind=kind, assumptions=assumptions, diagnostics=diagnostics,
                           normalized=f"{lhs} {relation} {rhs}", agreement="failed")
    if any(note.severity == "error" for note in diagnostics):
        return result
    if relation not in {"==", "antiderivative", *_ORDER} or kind not in {"identity", "antiderivative", "ode", "inequality"}:
        result.diagnostics.append(DiagnosticNote(severity="error", code="unsupported_claim",
                                                message="Unsupported relation or verification kind."))
        return result
    domains = {item.name: item.domain for item in assumptions}
    left, ltree = _read_math(lhs, domains)
    right, rtree = _read_math(rhs, domains)
    names = {symbol.name for expr in (left, right) for symbol in getattr(expr, "free_symbols", ())}
    matrix_names = _matrix_candidates(ltree, domains, names) | _matrix_candidates(rtree, domains, names)
    try:
        left, right = _parts(left, right, kind, relation, request["variable"])
        if not isinstance(left, sp.Expr) or not isinstance(right, sp.Expr):
            raise ValueError("Expected arithmetic expressions after constructing the residual.")
    except (TypeError, ValueError, ArithmeticError, NotImplementedError) as exc:
        result.diagnostics.append(DiagnosticNote(severity="error", code="invalid_claim", message=str(exc)))
        return result
    try:
        residual = (left - right).doit()
        simplified = sp.simplify(residual)
        if simplified != 0:
            simplified = sp.trigsimp(sp.expand(simplified))
        if relation in _ORDER:
            symbolically_true = _ORDER[relation](simplified, 0) is sp.S.true
        else:
            symbolically_true = simplified == 0
        result.latex = sp.latex(simplified)
        result.runs.append(EngineRun(engine="sympy", engine_version=sp.__version__, ok=True,
                                     result=str(simplified), latex=result.latex,
                                     details={"symbolically_true": symbolically_true,
                                              "scalar_interpretation": bool(matrix_names)}))
    except (TypeError, ValueError, ArithmeticError, NotImplementedError) as exc:
        symbolically_true = False
        result.runs.append(EngineRun(engine="sympy", engine_version=sp.__version__, ok=False, error=str(exc)))
    if matrix_names and relation == "==" and kind == "identity":
        counterexample, samples = _matrix_probe(lhs, rhs, matrix_names, assumptions, names)
        result.runs.append(EngineRun(engine="sympy_matrix", engine_version=sp.__version__, ok=samples > 0,
                                     details={"samples": samples},
                                     error="No admissible 2-by-2 matrix evaluation." if not samples else ""))
        if counterexample is not None:
            result.counterexamples.append(counterexample)
            result.ok, result.agreement = True, "refuted"
            return result
    if matrix_names:
        result.ok = any(run.ok for run in result.runs)
        result.agreement = "single_engine" if result.ok else "failed"
        result.diagnostics.append(DiagnosticNote(severity="info", code="matrix_verification_inconclusive",
                                                 message="Scalar algebra does not establish a matrix identity."))
        return result
    if not isinstance(left, sp.Expr) or not isinstance(right, sp.Expr):
        return result
    import mpmath

    symbols = sorted(left.free_symbols | right.free_symbols, key=lambda s: s.name)
    counterexample, samples = _numeric_probe(left, right, symbols, domains, relation)
    result.runs.append(EngineRun(engine="mpmath", engine_version=mpmath.__version__, ok=samples > 0,
                                 details={"samples": samples, "precision_digits": 50},
                                 error="No admissible finite sample could be evaluated." if not samples else ""))
    result.ok = any(run.ok for run in result.runs)
    if counterexample is not None:
        result.counterexamples.append(counterexample)
        result.agreement = "refuted"
        if symbolically_true:
            result.diagnostics.append(DiagnosticNote(severity="warning", code="symbolic_numeric_disagreement",
                                                     message="A numerical witness contradicts the symbolic result."))
    elif symbolically_true and samples:
        result.agreement = "agreed"
    elif result.ok:
        result.agreement = "single_engine"
    if len(symbols) == 1:
        var = symbols[0]
        ce = result.counterexamples[0] if result.counterexamples else None
        result.graph = build_graph_spec(
            [(left, lhs[:36], False), (right, rhs[:36], True)],
            var=var,
            title=f"{lhs} {relation} {rhs}",
            assumptions=domains,
            counterexample=ce,
        )
    return result


def _matrix_input(data: Sequence[Sequence[str | int | float]]) -> sp.ImmutableMatrix:
    if (not data or isinstance(data, (str, bytes)) or any(not isinstance(row, (list, tuple)) for row in data)
            or not data[0] or any(len(row) != len(data[0]) for row in data)):
        raise ValueError("Expected a nonempty rectangular matrix; rows must have equal length.")
    rows = []
    for row in data:
        cells = []
        for item in row:
            if type(item) not in {str, int, float}:
                raise ValueError("Matrix entries must be numbers or numeric strings.")
            value, _ = _read_math(str(item), {}, evaluate=True)
            if not isinstance(value, sp.Expr) or value.is_number is not True or value.is_finite is not True:
                raise ValueError(f"Matrix entry must be a finite number: {item!r}.")
            cells.append(value)
        rows.append(cells)
    return sp.ImmutableMatrix(rows)


def _analyze_matrix(data: Sequence[Sequence[str | int | float]]) -> ComputeResult:
    import numpy as np
    import scipy
    from scipy import linalg
    from scipy.optimize import linear_sum_assignment

    result = ComputeResult(ok=False, kind="matrix", agreement="failed")
    try:
        matrix = _matrix_input(data)
    except (TypeError, ValueError, SyntaxError, AttributeError, ArithmeticError) as exc:
        result.diagnostics.append(DiagnosticNote(severity="error", code="matrix_input", message=str(exc)))
        return result
    rows, columns = matrix.shape
    square = rows == columns
    exact: dict[str, Any] = {"shape": [rows, columns], "rank": matrix.rank(), "square": square}
    eigenvalues = {}
    det_latex = ""
    trace_latex = ""
    charpoly_latex = ""
    eigvals_latex: list[str] = []
    inverse_latex = ""
    pinv_latex = ""
    if square:
        det = matrix.det()
        trace = matrix.trace()
        charpoly_expr = matrix.charpoly("lambda").as_expr()
        exact.update(det=str(det), trace=str(trace), charpoly=str(charpoly_expr),
                     symmetric=matrix.is_symmetric(), hermitian=matrix.is_hermitian)
        det_latex = sp.latex(det)
        trace_latex = sp.latex(trace)
        charpoly_latex = sp.latex(charpoly_expr)
        eigenvalues = matrix.eigenvals(error_when_incomplete=False)
        exact["eigenvalues"] = {str(value): multiplicity for value, multiplicity in eigenvalues.items()}
        eigvals_latex = [
            f"{sp.latex(value)}" + (rf"\;(\times {multiplicity})" if multiplicity > 1 else "")
            for value, multiplicity in eigenvalues.items()
        ]
        if det.is_zero is False:
            inv_mat = matrix.inv()
            exact["inverse"] = str(inv_mat)
            inverse_latex = sp.latex(inv_mat)
    singular = square and exact["rank"] < rows
    if singular:
        result.diagnostics.append(DiagnosticNote(severity="warning", code="singular_matrix",
                                                 message="The exact determinant is zero; no inverse exists."))
    if (singular or exact["rank"] < min(rows, columns)) and max(rows, columns) <= 6:
        try:
            pinv_latex = sp.latex(sp.simplify(matrix.pinv()))
        except Exception:
            pinv_latex = ""
    result.normalized, result.latex = str(matrix), sp.latex(matrix)
    result.runs.append(EngineRun(engine="sympy", engine_version=sp.__version__, ok=True,
                                 result=result.normalized, latex=result.latex, details=exact))
    result.ok, result.agreement = True, "single_engine"
    cond_out: Any = None
    pos_def: bool | None = None
    try:
        array = np.array(matrix.tolist(), dtype=complex)
        singular_values = linalg.svdvals(array)
        rank = int(np.linalg.matrix_rank(array))
        cond = float(singular_values[0]/singular_values[-1]) if singular_values[-1] and not singular else math.inf
        cond_out = round(cond, 6) if math.isfinite(cond) else "infinity"
        numeric: dict[str, Any] = dict(shape=list(array.shape), rank=rank, singular_values=singular_values.tolist(),
                                       condition_number=cond if math.isfinite(cond) else "infinity")
        agrees = rank == exact["rank"]
        if square:
            eigen = linalg.eigvals(array)
            numeric["eigenvalues"] = [str(v.item()) for v in eigen]
            pos_def = bool(exact["hermitian"] and np.all(linalg.eigvalsh(array) > 0))
            numeric["positive_definite"] = pos_def
            if not eigvals_latex:
                eigvals_latex = [
                    f"{v.real:.4g}" if abs(v.imag) < 1e-9 else f"{v.real:.4g}{v.imag:+.4g}i"
                    for v in eigen
                ]
            reference = np.array([complex(v.evalf()) for v, count in eigenvalues.items() for _ in range(count)])
            if len(reference) == len(eigen):
                r, c = linear_sum_assignment(abs(reference[:, None] - eigen))
                agrees = agrees and bool(np.allclose(reference[r], eigen[c], rtol=1e-6, atol=1e-8))
            else:
                result.diagnostics.append(DiagnosticNote(severity="info", code="exact_eigenvalues_incomplete",
                                                         message="SymPy did not supply a complete exact spectrum."))
        if singular or rank < min(rows, columns):
            pinv_arr = linalg.pinv(array)
            numeric["pinv"] = [[str(v.item()) if v.imag else float(v.real) for v in row]
                               for row in pinv_arr]
            if not pinv_latex:
                rows_tex = " \\\\ ".join(
                    " & ".join(
                        f"{v.real:.4g}" if abs(v.imag) < 1e-9 else f"{v.real:.4g}{v.imag:+.4g}i"
                        for v in row
                    )
                    for row in pinv_arr
                )
                pinv_latex = r"\begin{bmatrix}" + rows_tex + r"\end{bmatrix}"
        if cond > 1e10 and not singular:
            result.diagnostics.append(DiagnosticNote(severity="warning", code="ill_conditioned_matrix",
                                                     message=f"The 2-norm condition number exceeds 1e10 ({cond:.3g})."))
        result.runs.append(EngineRun(engine="scipy", engine_version=scipy.__version__, ok=True, details=numeric))
        result.agreement = "agreed" if agrees else "disagreed"
        if not agrees:
            result.diagnostics.append(DiagnosticNote(severity="warning", code="matrix_numeric_disagreement",
                                                     message="The exact and numerical rank or spectrum disagree."))
    except (TypeError, ValueError, ArithmeticError, np.linalg.LinAlgError) as exc:
        result.runs.append(EngineRun(engine="scipy", engine_version=scipy.__version__, ok=False, error=str(exc)))
    matrix_summary: dict[str, Any] = {
        "shape": [rows, columns],
        "rank": exact["rank"],
        "is_square": square,
        "is_singular": singular,
        "is_symmetric": bool(exact.get("symmetric")) if square else False,
        "is_hermitian": bool(exact.get("hermitian")) if square else False,
        "positive_definite": pos_def,
        "det_latex": det_latex,
        "trace_latex": trace_latex,
        "charpoly_latex": charpoly_latex,
        "eigvals_latex": eigvals_latex,
        "cond": cond_out,
        "inverse_latex": inverse_latex,
        "pinv_latex": pinv_latex,
    }
    exact["matrix_summary"] = matrix_summary
    result.matrix_summary = matrix_summary
    return result


def _format_numeric_approx(expr: sp.Basic) -> str:
    if not isinstance(expr, sp.Expr) or expr.free_symbols:
        return ""
    try:
        val = expr.evalf(15)
        if val.is_real:
            f = float(val)
            if not math.isfinite(f):
                return ""
            return f"{f:.12g}"
        re_p, im_p = val.as_real_imag()
        rf, imf = float(re_p), float(im_p)
        if math.isfinite(rf) and math.isfinite(imf):
            if abs(imf) < 1e-13:
                return f"{rf:.12g}"
            return f"{rf:.10g}{imf:+.10g}i"
    except Exception:
        return ""
    return ""


def _quick_eval(request: dict[str, Any]) -> ComputeResult:
    expr_text = str(request["expr"])
    supplied = [Assumption.model_validate(item) for item in request["assumptions"]]
    assumptions, diagnostics = inspect_expression(expr_text, supplied)
    result = ComputeResult(ok=False, kind="eval", assumptions=assumptions, diagnostics=diagnostics,
                           normalized=expr_text, agreement="failed")
    if any(note.severity == "error" for note in diagnostics):
        return result
    domains = {item.name: item.domain for item in assumptions}
    try:
        parsed, _ = _read_math(expr_text, domains, evaluate=False)
        if not isinstance(parsed, sp.Expr):
            raise ValueError("Expected a mathematical expression.")
        is_calculus = bool(parsed.atoms(sp.Integral, sp.Derivative, sp.Sum, sp.Product, sp.Limit))
        result.kind = "calculus" if is_calculus else "eval"
        evaluated = parsed.doit()
        try:
            simplified = sp.simplify(evaluated)
        except Exception:
            simplified = evaluated
        if isinstance(simplified, sp.Integral) or isinstance(simplified, sp.Sum) or isinstance(simplified, sp.Limit):
            simplified = evaluated
        numeric = _format_numeric_approx(simplified)
        res_latex = sp.latex(simplified)
        input_latex = sp.latex(parsed)
        graph = None
        if isinstance(parsed, sp.Integral) and len(parsed.limits) == 1:
            lim = parsed.limits[0]
            var = lim[0]
            if isinstance(var, sp.Symbol) and not (parsed.function.free_symbols - {var}):
                x_bounds = None
                if len(lim) == 3:
                    try:
                        lo_f, hi_f = float(lim[1].evalf()), float(lim[2].evalf())
                        if math.isfinite(lo_f) and math.isfinite(hi_f) and hi_f > lo_f:
                            x_bounds = (lo_f, hi_f)
                    except Exception:
                        x_bounds = None
                graph = build_graph_spec(
                    [(parsed.function, str(parsed.function)[:32], False)],
                    var=var,
                    title=str(parsed.function),
                    assumptions=domains,
                    x_bounds=x_bounds,
                )
        elif isinstance(parsed, sp.Derivative) and len(parsed.variables) >= 1:
            var = parsed.variables[0]
            if isinstance(var, sp.Symbol) and not (parsed.expr.free_symbols - {var}) and not (simplified.free_symbols - {var}):
                graph = build_graph_spec(
                    [(simplified, "f'(x)", False), (parsed.expr, "f(x)", True)],
                    var=var,
                    title=f"d/d{var} ({parsed.expr})",
                    assumptions=domains,
                )
        elif len(simplified.free_symbols) == 1:
            var = next(iter(simplified.free_symbols))
            if isinstance(var, sp.Symbol):
                graph = build_graph_spec(
                    [(simplified, str(simplified)[:32], False)],
                    var=var,
                    title=str(simplified),
                    assumptions=domains,
                )
        result.ok = True
        result.normalized = str(simplified)
        result.latex = res_latex
        result.agreement = "single_engine"
        result.graph = graph
        result.runs.append(EngineRun(
            engine="sympy",
            engine_version=sp.__version__,
            ok=True,
            result=str(simplified),
            latex=res_latex,
            details={
                "exact": str(simplified),
                "numeric": numeric,
                "input_latex": input_latex,
            },
        ))
    except (TypeError, ValueError, ArithmeticError, NotImplementedError, AttributeError) as exc:
        result.diagnostics.append(DiagnosticNote(severity="error", code="eval_error", message=str(exc)))
    return result


def _quick_plot(request: dict[str, Any]) -> ComputeResult:
    exprs_raw = [str(item) for item in request["exprs"]]
    supplied = [Assumption.model_validate(item) for item in request["assumptions"]]
    all_domains: list[Assumption] = list(supplied)
    all_notes: list[DiagnosticNote] = []
    for raw in exprs_raw:
        doms, notes = inspect_expression(raw, all_domains)
        all_domains = list({item.name: item for item in (*all_domains, *doms)}.values())
        all_notes = list({(n.code, n.message): n for n in (*all_notes, *notes)}.values())
    result = ComputeResult(ok=False, kind="plot", assumptions=all_domains, diagnostics=all_notes,
                           normalized=f"plot({', '.join(exprs_raw)})", agreement="failed")
    if any(n.severity == "error" for n in all_notes):
        return result
    domains = {item.name: item.domain for item in all_domains}
    parsed_list: list[tuple[sp.Expr, str]] = []
    free_vars: set[sp.Symbol] = set()
    try:
        for raw in exprs_raw:
            parsed, _ = _read_math(raw, domains, evaluate=False)
            if not isinstance(parsed, sp.Expr):
                raise ValueError("plot() expects real mathematical expressions.")
            evaluated = parsed.doit()
            parsed_list.append((evaluated, raw))
            free_vars.update(s for s in evaluated.free_symbols if isinstance(s, sp.Symbol))
        if len(free_vars) > 1:
            raise ValueError("2D plot supports at most one real variable.")
        var = next(iter(free_vars)) if free_vars else sp.Symbol("x")
        curves = [(expr, label[:36], idx > 0) for idx, (expr, label) in enumerate(parsed_list)]
        graph = build_graph_spec(curves, var=var, title=", ".join(exprs_raw), assumptions=domains)
        if graph is None:
            raise ValueError("Expression could not be plotted as a real 1-variable function.")
        result.ok = True
        result.latex = ",\\; ".join(sp.latex(e) for e, _ in parsed_list)
        result.graph = graph
        result.agreement = "single_engine"
        result.runs.append(EngineRun(engine="sympy", engine_version=sp.__version__, ok=True,
                                     result=result.normalized, latex=result.latex,
                                     details={"curves": len(parsed_list)}))
    except (TypeError, ValueError, ArithmeticError, NotImplementedError, AttributeError) as exc:
        result.diagnostics.append(DiagnosticNote(severity="error", code="plot_error", message=str(exc)))
    return result


def _pick_var(expr: sp.Expr, explicit: str = "") -> sp.Symbol:
    by_name = {s.name: s for s in expr.free_symbols if isinstance(s, sp.Symbol)}
    if explicit:
        return by_name.get(explicit.strip(), sp.Symbol(explicit.strip()))
    if "x" in by_name:
        return by_name["x"]
    if len(by_name) == 1:
        return next(iter(by_name.values()))
    return sp.Symbol("x")


def _finish_cas(
    result: ComputeResult, exact: str, tex: str, numeric: str | None = None, graph: dict[str, Any] | None = None,
) -> ComputeResult:
    details: dict[str, Any] = {"exact": exact}
    if numeric is not None:
        details["numeric"] = numeric
    result.ok, result.normalized, result.latex, result.agreement = True, exact, tex, "single_engine"
    if graph is not None:
        result.graph = graph
    result.runs.append(EngineRun(engine="sympy", engine_version=sp.__version__, ok=True, result=exact, latex=tex, details=details))
    return result


def _quick_cas(request: dict[str, Any]) -> ComputeResult:
    cmd = str(request["command"]).lower()
    raw_args = [str(a) for a in request["args"]]
    supplied = [Assumption.model_validate(item) for item in request["assumptions"]]
    domains = {item.name: item.domain for item in supplied}
    result = ComputeResult(ok=False, kind=cmd, assumptions=list(supplied),
                           normalized=f"{cmd}({', '.join(raw_args)})", agreement="failed")

    def _parse_expr_arg(raw: str) -> sp.Expr:
        norm = latex_to_compute(raw)
        val, _ = _read_math(norm, domains, evaluate=False)
        if not isinstance(val, sp.Expr):
            raise ValueError(f"Expected a mathematical expression in {cmd}(...): {raw!r}")
        return val.doit()

    try:
        if cmd in {"rref", "det", "inv", "eig"}:
            mat_rows = parse_latex_matrix(raw_args[0])
            if mat_rows is None:
                raise ValueError(f"{cmd}(...) expects a matrix, e.g. {cmd}([[1,2],[3,4]]).")
            mat = _matrix_input(mat_rows)
            if cmd == "rref":
                rref_mat, pivots = mat.rref()
                res_str = f"RREF = {rref_mat}, pivots = {list(pivots)}"
                res_tex = sp.latex(rref_mat) + rf",\quad \text{{pivots}} = {list(pivots)}"
            elif cmd == "det":
                if mat.rows != mat.cols:
                    raise ValueError("Determinant requires a square matrix.")
                val = sp.simplify(mat.det())
                res_str, res_tex = str(val), sp.latex(val)
            elif cmd == "inv":
                if mat.rows != mat.cols:
                    raise ValueError("Inverse requires a square matrix.")
                if mat.det().is_zero:
                    pinv = sp.simplify(mat.pinv())
                    result.diagnostics.append(DiagnosticNote(severity="warning", code="singular_matrix",
                                                             message="Matrix is singular; showing Moore-Penrose pseudoinverse."))
                    res_str, res_tex = str(pinv), sp.latex(pinv)
                else:
                    inv_m = sp.simplify(mat.inv())
                    res_str, res_tex = str(inv_m), sp.latex(inv_m)
            else:
                if mat.rows != mat.cols:
                    raise ValueError("Eigenvalues require a square matrix.")
                eigs = mat.eigenvals(error_when_incomplete=False)
                res_str = str({str(k): v for k, v in eigs.items()})
                res_tex = r",\quad ".join(
                    f"\\lambda = {sp.latex(k)}" + (rf"\;(\times {v})" if v > 1 else "")
                    for k, v in eigs.items()
                )
            return _finish_cas(result, res_str, res_tex)

        if cmd == "solve":
            rel = split_top_level_relation(raw_args[0])
            if rel is not None and rel[1] == "==":
                lhs_e, rhs_e = _parse_expr_arg(rel[0]), _parse_expr_arg(rel[2])
                target = lhs_e - rhs_e
            else:
                lhs_e, rhs_e = _parse_expr_arg(raw_args[0]), sp.S.Zero
                target = lhs_e
            var = _pick_var(target, raw_args[1] if len(raw_args) >= 2 else "")
            sols = sp.solve(target, var)
            if isinstance(sols, list):
                res_str = f"[{', '.join(str(s) for s in sols)}]"
                if not sols:
                    res_tex = rf"{sp.latex(var)} \in \varnothing"
                elif len(sols) == 1:
                    res_tex = f"{sp.latex(var)} = {sp.latex(sols[0])}"
                else:
                    res_tex = rf"{sp.latex(var)} \in \left\{{ {', '.join(sp.latex(s) for s in sols)} \right\}}"
            else:
                res_str, res_tex = str(sols), sp.latex(sols)
            numeric = ", ".join(_format_numeric_approx(s) for s in sols if _format_numeric_approx(s)) if isinstance(sols, list) else ""
            graph = None
            if not ((lhs_e.free_symbols | rhs_e.free_symbols) - {var}):
                curves = [(lhs_e, str(lhs_e)[:32], False)]
                if rhs_e != 0:
                    curves.append((rhs_e, str(rhs_e)[:32], True))
                graph = build_graph_spec(curves, var=var, title=f"solve({raw_args[0]})", assumptions=domains)
            return _finish_cas(result, res_str, res_tex, numeric=numeric, graph=graph)

        expr = _parse_expr_arg(raw_args[0])
        if cmd in {"factor", "expand", "simplify"}:
            if cmd == "factor":
                out_expr = sp.factor(expr)
            elif cmd == "expand":
                out_expr = sp.expand(expr)
            else:
                out_expr = sp.simplify(expr)
            numeric = _format_numeric_approx(out_expr)
            graph = None
            if len(out_expr.free_symbols) == 1:
                var = next(iter(out_expr.free_symbols))
                if isinstance(var, sp.Symbol):
                    graph = build_graph_spec([(out_expr, str(out_expr)[:32], False)], var=var, title=str(out_expr), assumptions=domains)
            res_str, res_tex = str(out_expr), sp.latex(out_expr)
        elif cmd == "series":
            var = _pick_var(expr, raw_args[1] if len(raw_args) >= 2 else "")
            x0 = _parse_expr_arg(raw_args[2]) if len(raw_args) >= 3 else sp.S.Zero
            order = max(1, min(int(_parse_expr_arg(raw_args[3])), 16)) if len(raw_args) >= 4 else 6
            ser = sp.series(expr, var, x0, order)
            poly = ser.removeO()
            res_str, res_tex, numeric = str(ser), sp.latex(ser), ""
            graph = None
            if not ((expr.free_symbols | poly.free_symbols) - {var}):
                graph = build_graph_spec(
                    [(expr, str(expr)[:28], False), (poly, f"T_{order - 1}({var})", True)],
                    var=var,
                    title=f"series({expr}, {var}={x0})",
                    assumptions=domains,
                )
        elif cmd == "diff":
            var = _pick_var(expr, raw_args[1] if len(raw_args) >= 2 else "")
            order = max(1, min(int(_parse_expr_arg(raw_args[2])), 8)) if len(raw_args) >= 3 else 1
            out_expr = sp.simplify(sp.diff(expr, var, order))
            res_str, res_tex, numeric = str(out_expr), sp.latex(out_expr), _format_numeric_approx(out_expr)
            graph = None
            if not ((expr.free_symbols | out_expr.free_symbols) - {var}):
                graph = build_graph_spec(
                    [(out_expr, f"d^{order}/d{var}^{order}" if order > 1 else f"f'({var})", False), (expr, f"f({var})", True)],
                    var=var,
                    title=f"diff({expr}, {var})",
                    assumptions=domains,
                )
        elif cmd == "integrate":
            var = _pick_var(expr, raw_args[1] if len(raw_args) >= 2 else "")
            x_bounds = None
            if len(raw_args) >= 4:
                lo, hi = _parse_expr_arg(raw_args[2]), _parse_expr_arg(raw_args[3])
                out_expr = sp.simplify(sp.integrate(expr, (var, lo, hi)))
                try:
                    lo_f, hi_f = float(lo.evalf()), float(hi.evalf())
                    if math.isfinite(lo_f) and math.isfinite(hi_f) and hi_f > lo_f:
                        x_bounds = (lo_f, hi_f)
                except Exception:
                    x_bounds = None
            else:
                out_expr = sp.simplify(sp.integrate(expr, var))
            res_str, res_tex, numeric = str(out_expr), sp.latex(out_expr), _format_numeric_approx(out_expr)
            graph = None
            if not (expr.free_symbols - {var}):
                graph = build_graph_spec([(expr, str(expr)[:32], False)], var=var, title=f"integrate({expr})",
                                         assumptions=domains, x_bounds=x_bounds)
        elif cmd == "limit":
            var = _pick_var(expr, raw_args[1] if len(raw_args) >= 2 else "")
            pt = _parse_expr_arg(raw_args[2]) if len(raw_args) >= 3 else sp.S.Zero
            direction = raw_args[3].strip().strip("'\"") if len(raw_args) >= 4 else "+"
            if direction not in {"+", "-", "+-"}:
                direction = "+"
            out_expr = sp.limit(expr, var, pt, dir=direction)
            res_str, res_tex, numeric = str(out_expr), sp.latex(out_expr), _format_numeric_approx(out_expr)
            graph = None
            if not (expr.free_symbols - {var}):
                x_bounds = None
                try:
                    pf = float(pt.evalf())
                    if math.isfinite(pf):
                        x_bounds = (pf - 3.0, pf + 3.0)
                except Exception:
                    x_bounds = None
                graph = build_graph_spec([(expr, str(expr)[:32], False)], var=var, title=f"limit({expr}, {var}->{pt})",
                                         assumptions=domains, x_bounds=x_bounds)
        else:
            raise ValueError(f"Unsupported CAS command: {cmd}")
        _finish_cas(result, res_str, res_tex, numeric=numeric, graph=graph)
    except (TypeError, ValueError, ArithmeticError, NotImplementedError, AttributeError) as exc:
        result.diagnostics.append(DiagnosticNote(severity="error", code="cas_error", message=str(exc)))
    return result


def _dispatch_python(request: dict[str, Any], evaluate_code: Any) -> dict[str, Any]:
    match request["operation"]:
        case "eval":
            return _eval_python(request, evaluate_code)
        case "claim":
            result = _verify(request)
        case "matrix":
            result = _analyze_matrix(request["data"])
        case "quick_eval":
            result = _quick_eval(request)
        case "quick_plot":
            result = _quick_plot(request)
        case "quick_cas":
            result = _quick_cas(request)
        case _:
            raise ValueError("Unknown Python worker operation.")
    return {"details": {"compute_result": result.model_dump(mode="json")}}


_WORKER_SCRIPT = _EVAL_SCRIPT + '''
# -I ignores ambient import paths; admit only the caller's trusted package roots.
sys.path[:0] = sys.argv[1:]
from mpcompute.python_engine import _dispatch_python, sp
run_worker(lambda req: _dispatch_python(req, evaluate_code), sys.version.split()[0])
'''


class PythonComputeWorker(_JsonLineWorker):
    """Lazy Python compute process for trusted code and constrained math expressions."""

    def __init__(self, *, idle_timeout_s: float = 300.0):
        super().__init__("python", idle_timeout_s)

    def _python_request(self, request: Mapping[str, Any], timeout_s: float | None) -> EngineRun:
        env = dict(os.environ, MPLBACKEND="Agg")
        roots = dict.fromkeys(str(Path(file).resolve().parents[1]) for file in (__file__, _process_helpers.__file__))
        argv = [sys.executable, "-I", "-u", "-c", _WORKER_SCRIPT, *roots]
        return self._request(argv, request, timeout_s=timeout_s, env=env)

    def eval_code(self, code: str, *, inputs: Mapping[str, Any] | None = None, timeout_s: float | None = None,
                  artifact_dir: Path | str | None = None) -> EngineRun:
        """Evaluate trusted Python with fresh globals; save open figures if requested."""
        return self._python_request(dict(operation="eval", code=code, inputs=dict(inputs or {}),
                                         artifact_dir=str(Path(artifact_dir).absolute()) if artifact_dir else None),
                                    timeout_s)

    def verify_claim(self, lhs: str, rhs: str, *, relation: str = "==", assumptions: Sequence[Assumption] = (),
                     kind: str = "identity", variable: str = "", timeout_s: float | None = None) -> ComputeResult:
        """Compare symbolic and numeric evidence for a claim without claiming proof from samples."""
        if kind == "identity" and relation != "==":
            kind = "antiderivative" if relation == "antiderivative" else "inequality" if relation in _ORDER else kind
        run = self._python_request(dict(operation="claim", lhs=lhs, rhs=rhs, relation=relation,
                                        assumptions=[item.model_dump() for item in assumptions], kind=kind,
                                        variable=variable), timeout_s)
        if run.ok:
            return ComputeResult.model_validate(run.details["compute_result"])
        return ComputeResult(ok=False, kind=kind, assumptions=list(assumptions), runs=[run], agreement="failed",
                             diagnostics=[DiagnosticNote(severity="error", code="worker_error", message=run.error)])

    def analyze_matrix(self, matrix_data: Sequence[Sequence[str | int | float]], *,
                       timeout_s: float | None = None) -> ComputeResult:
        """Analyze an exact matrix and cross-check its properties using SciPy."""
        run = self._python_request(dict(operation="matrix", data=matrix_data), timeout_s)
        if run.ok:
            return ComputeResult.model_validate(run.details["compute_result"])
        return ComputeResult(ok=False, kind="matrix", runs=[run], agreement="failed",
                             diagnostics=[DiagnosticNote(severity="error", code="worker_error", message=run.error)])

    def quick_eval(self, expr: str, *, assumptions: Sequence[Assumption] = (), timeout_s: float | None = None) -> ComputeResult:
        """Safely parse and evaluate a normalized mathematical expression or calculus form."""
        run = self._python_request(dict(operation="quick_eval", expr=expr,
                                        assumptions=[item.model_dump() for item in assumptions]), timeout_s)
        if run.ok:
            return ComputeResult.model_validate(run.details["compute_result"])
        return ComputeResult(ok=False, kind="eval", assumptions=list(assumptions), runs=[run], agreement="failed",
                             diagnostics=[DiagnosticNote(severity="error", code="worker_error", message=run.error)])

    def quick_plot(self, exprs: Sequence[str], *, assumptions: Sequence[Assumption] = (), timeout_s: float | None = None) -> ComputeResult:
        """Build an interactive 2D graph spec for one or more 1-variable real expressions."""
        run = self._python_request(dict(operation="quick_plot", exprs=list(exprs),
                                        assumptions=[item.model_dump() for item in assumptions]), timeout_s)
        if run.ok:
            return ComputeResult.model_validate(run.details["compute_result"])
        return ComputeResult(ok=False, kind="plot", assumptions=list(assumptions), runs=[run], agreement="failed",
                             diagnostics=[DiagnosticNote(severity="error", code="worker_error", message=run.error)])

    def quick_cas(self, command: str, args: Sequence[str], *, assumptions: Sequence[Assumption] = (),
                  timeout_s: float | None = None) -> ComputeResult:
        """Run a direct deterministic CAS command (solve, factor, expand, simplify, series, diff, integrate, limit, rref/det/inv/eig)."""
        run = self._python_request(dict(operation="quick_cas", command=command, args=list(args),
                                        assumptions=[item.model_dump() for item in assumptions]), timeout_s)
        if run.ok:
            return ComputeResult.model_validate(run.details["compute_result"])
        return ComputeResult(ok=False, kind=command, assumptions=list(assumptions), runs=[run], agreement="failed",
                             diagnostics=[DiagnosticNote(severity="error", code="worker_error", message=run.error)])


__all__ = ["PythonComputeWorker", "inspect_expression"]
