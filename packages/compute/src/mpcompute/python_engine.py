"""Isolated Python execution and independent symbolic/numeric math checks."""

from __future__ import annotations

import ast
import json
import math
import operator
import os
import re
import select
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import sympy as sp
from sympy.core.function import AppliedUndef
from sympy.parsing.sympy_parser import auto_number, parse_expr, rationalize

from mpcore import process as _process_helpers
from mpcore.process import _leader_is_running, _terminate_process_group, _validate_positive_timeout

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
    "Sum", "Product", "Integral", "Derivative", "diff", "Eq", "Ne", "Piecewise", "And", "Or",
)}
_FUNCTIONS.update(ln=sp.log, log2=lambda x: sp.log(x, 2), log10=lambda x: sp.log(x, 10))
_PARSE_GLOBALS = {name: getattr(sp, name) for name in (
    "Integer", "Float", "Rational", "Add", "Mul", "Pow", "Eq", "Ne", "Lt", "Le", "Gt", "Ge",
)} | {"__builtins__": {}}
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

    def write(self, text):
        remaining = max(0, 262144 - self.tell())
        if len(text) > remaining:
            self.truncated = True
        super().write(text[:remaining])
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
            output = CappedOutput()
            try:
                with contextlib.redirect_stdout(output):
                    response = dispatch(json.loads(line))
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
    """One lazy, lock-serialized request stream with a dedicated process group."""

    def __init__(self, engine: str, idle_timeout_s: float):
        self._engine = engine
        self._idle_timeout = _validate_positive_timeout(idle_timeout_s, "idle_timeout_s")
        self._lock = threading.Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._timer: threading.Timer | None = None

    def _cancel_idle(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _stop(self) -> None:
        self._cancel_idle()
        proc, self._process = self._process, None
        if proc is None:
            return
        try:
            # Do not poll/reap the leader before signaling any surviving group members.
            _terminate_process_group(proc, proc.pid, grace_seconds=0.2)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

    def _idle(self) -> None:
        with self._lock:
            # A previously canceled callback may have been waiting for the lock.
            if self._timer is threading.current_thread():
                self._stop()

    def _transfer(self, proc: subprocess.Popen[bytes], payload: bytes, deadline: float,
                  stderr: bytearray) -> dict[str, Any]:
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        stdin, stdout, err = (stream.fileno() for stream in (proc.stdin, proc.stdout, proc.stderr))
        pos = 0
        reply = bytearray()
        readers = [stdout, err]
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            ready, writable, _ = select.select(readers, [stdin] if pos < len(payload) else [], [], remaining)
            if stdin in writable:
                try:
                    pos += os.write(stdin, payload[pos:pos + 65_536])
                except BlockingIOError:
                    # Readiness can race with a short write on a nonblocking pipe.
                    pass
            if err in ready:
                chunk = os.read(err, 65_536)
                if not chunk:
                    readers.remove(err)
                stderr.extend(chunk)
                del stderr[:-4096]
            if stdout in ready:
                chunk = os.read(stdout, 65_536)
                if not chunk:
                    raise EOFError("Worker exited without a response.")
                reply.extend(chunk)
                if len(reply) > _MAX_FRAME:
                    raise ValueError("Worker response exceeds the size limit.")
                if reply.endswith(b"\n"):
                    return json.loads(reply)

    def _request(self, argv: Sequence[str], request: Mapping[str, Any], *, timeout_s: float,
                 env: Mapping[str, str] | None = None) -> EngineRun:
        timeout = _validate_positive_timeout(timeout_s, "timeout_s")
        deadline = time.monotonic() + timeout
        try:
            payload = (json.dumps(request, allow_nan=False) + "\n").encode()
            if len(payload) > _MAX_FRAME:
                raise ValueError("Worker request exceeds the size limit.")
        except (TypeError, ValueError) as exc:
            return EngineRun(engine=self._engine, ok=False, error=f"Invalid worker request: {exc}")
        if not self._lock.acquire(timeout=max(0, min(threading.TIMEOUT_MAX, deadline - time.monotonic()))):
            return EngineRun(engine=self._engine, ok=False, error=f"Timed out waiting for worker ({timeout:g}s).")
        stderr = bytearray()
        try:
            if time.monotonic() >= deadline:
                return EngineRun(engine=self._engine, ok=False, error=f"Timed out waiting for worker ({timeout:g}s).")
            self._cancel_idle()
            if self._process is not None and not _leader_is_running(self._process):
                self._stop()
            if self._process is None:
                self._process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                 stderr=subprocess.PIPE, start_new_session=True, env=env)
                assert self._process.stdin is not None
                os.set_blocking(self._process.stdin.fileno(), False)
            response = self._transfer(self._process, payload, deadline, stderr)
            run = EngineRun(engine=self._engine, **response)
            self._timer = threading.Timer(self._idle_timeout, self._idle)
            self._timer.daemon = True
            self._timer.start()
            return run
        except TimeoutError:
            self._stop()
            return EngineRun(engine=self._engine, ok=False, error=f"Worker timed out after {timeout:g}s.")
        except (OSError, EOFError, TypeError, ValueError) as exc:
            self._stop()
            context = stderr.decode(errors="replace").strip()
            return EngineRun(engine=self._engine, ok=False, error=f"{exc}\n{context}".strip())
        except BaseException:
            self._stop()
            raise
        finally:
            self._lock.release()

    def close(self) -> None:
        """Terminate and reap the current worker; the next call can start another."""
        with self._lock:
            self._stop()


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
    if square:
        det = matrix.det()
        exact.update(det=str(det), trace=str(matrix.trace()), charpoly=str(matrix.charpoly().as_expr()),
                     symmetric=matrix.is_symmetric(), hermitian=matrix.is_hermitian)
        eigenvalues = matrix.eigenvals(error_when_incomplete=False)
        exact["eigenvalues"] = {str(value): multiplicity for value, multiplicity in eigenvalues.items()}
        if det.is_zero is False:
            exact["inverse"] = str(matrix.inv())
    singular = square and exact["rank"] < rows
    if singular:
        result.diagnostics.append(DiagnosticNote(severity="warning", code="singular_matrix",
                                                 message="The exact determinant is zero; no inverse exists."))
    result.normalized, result.latex = str(matrix), sp.latex(matrix)
    result.runs.append(EngineRun(engine="sympy", engine_version=sp.__version__, ok=True,
                                 result=result.normalized, latex=result.latex, details=exact))
    result.ok, result.agreement = True, "single_engine"
    try:
        array = np.array(matrix.tolist(), dtype=complex)
        singular_values = linalg.svdvals(array)
        rank = int(np.linalg.matrix_rank(array))
        cond = float(singular_values[0]/singular_values[-1]) if singular_values[-1] and not singular else math.inf
        numeric: dict[str, Any] = dict(shape=list(array.shape), rank=rank, singular_values=singular_values.tolist(),
                                       condition_number=cond if math.isfinite(cond) else "infinity")
        agrees = rank == exact["rank"]
        if square:
            eigen = linalg.eigvals(array)
            numeric["eigenvalues"] = [str(v.item()) for v in eigen]
            numeric["positive_definite"] = bool(exact["hermitian"] and np.all(linalg.eigvalsh(array) > 0))
            reference = np.array([complex(v.evalf()) for v, count in eigenvalues.items() for _ in range(count)])
            if len(reference) == len(eigen):
                r, c = linear_sum_assignment(abs(reference[:, None] - eigen))
                agrees = agrees and bool(np.allclose(reference[r], eigen[c], rtol=1e-6, atol=1e-8))
            else:
                result.diagnostics.append(DiagnosticNote(severity="info", code="exact_eigenvalues_incomplete",
                                                         message="SymPy did not supply a complete exact spectrum."))
        if singular or rank < min(rows, columns):
            numeric["pinv"] = [[str(v.item()) if v.imag else float(v.real) for v in row]
                               for row in linalg.pinv(array)]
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
    return result


def _dispatch_python(request: dict[str, Any], evaluate_code: Any) -> dict[str, Any]:
    match request["operation"]:
        case "eval":
            return _eval_python(request, evaluate_code)
        case "claim":
            result = _verify(request)
        case "matrix":
            result = _analyze_matrix(request["data"])
        case _:
            raise ValueError("Unknown Python worker operation.")
    return {"details": {"compute_result": result.model_dump(mode="json")}}


_WORKER_SCRIPT = _EVAL_SCRIPT + '''
# -I ignores ambient import paths; admit only the caller's trusted package roots.
sys.path[:0] = sys.argv[1:]
from mpcompute.python_engine import _dispatch_python, sp
run_worker(lambda req: _dispatch_python(req, evaluate_code), sp.__version__)
'''


class PythonComputeWorker(_JsonLineWorker):
    """Lazy Python compute process for trusted code and constrained math expressions."""

    def __init__(self, *, idle_timeout_s: float = 300.0):
        super().__init__("python", idle_timeout_s)

    def _python_request(self, request: Mapping[str, Any], timeout_s: float) -> EngineRun:
        env = dict(os.environ, MPLBACKEND="Agg")
        roots = dict.fromkeys(str(Path(file).resolve().parents[1]) for file in (__file__, _process_helpers.__file__))
        argv = [sys.executable, "-I", "-u", "-c", _WORKER_SCRIPT, *roots]
        return self._request(argv, request, timeout_s=timeout_s, env=env)

    def eval_code(self, code: str, *, inputs: Mapping[str, Any] | None = None, timeout_s: float = 20.0,
                  artifact_dir: Path | str | None = None) -> EngineRun:
        """Evaluate trusted Python with fresh globals; save open figures if requested."""
        return self._python_request(dict(operation="eval", code=code, inputs=dict(inputs or {}),
                                         artifact_dir=str(Path(artifact_dir).absolute()) if artifact_dir else None),
                                    timeout_s)

    def verify_claim(self, lhs: str, rhs: str, *, relation: str = "==", assumptions: Sequence[Assumption] = (),
                     kind: str = "identity", variable: str = "", timeout_s: float = 20.0) -> ComputeResult:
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
                       timeout_s: float = 20.0) -> ComputeResult:
        """Analyze an exact matrix and cross-check its properties using SciPy."""
        run = self._python_request(dict(operation="matrix", data=matrix_data), timeout_s)
        if run.ok:
            return ComputeResult.model_validate(run.details["compute_result"])
        return ComputeResult(ok=False, kind="matrix", runs=[run], agreement="failed",
                             diagnostics=[DiagnosticNote(severity="error", code="worker_error", message=run.error)])


__all__ = ["PythonComputeWorker", "inspect_expression"]
