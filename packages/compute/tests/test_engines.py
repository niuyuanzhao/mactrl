"""Integration tests for real local mathematical interpreters."""

from __future__ import annotations

import os
import time

import pytest
import sympy as sp

from mpcore.process import process_table, tree_descendants
from mpcompute.models import Assumption
from mpcompute.python_engine import PythonComputeWorker, inspect_expression
from mpcompute.sage_engine import SageComputeWorker, find_fricas_executable, find_sage_executable


@pytest.fixture
def python_worker(monkeypatch, tmp_path):
    monkeypatch.setenv("MPLCONFIGDIR", str(tmp_path / "matplotlib"))
    worker = PythonComputeWorker()
    try:
        yield worker
    finally:
        worker.close()


@pytest.fixture
def sage_worker(tmp_path):
    binary = find_sage_executable()
    if binary is None:
        pytest.skip("SageMath executable not installed")
    worker = SageComputeWorker(sage_bin=binary, env=dict(os.environ, DOT_SAGE=str(tmp_path / "sage")))
    try:
        yield worker
    finally:
        worker.close()


def codes(notes):
    return {note.code for note in notes}


def assert_pid_gone(pid: int) -> None:
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.02)
    pytest.fail(f"Worker process {pid} still exists")


def test_log_base_and_inferred_assumptions():
    explicit = Assumption(name="t", domain="integer")
    assumptions, notes = inspect_expression("log(x) + t", [explicit])
    assert assumptions == [explicit, Assumption(name="x", inferred=True)]
    assert notes[0].code == "log_base_ambiguity"
    assert "natural logarithm" in notes[0].message
    assert not inspect_expression("log(x, 10) + ln(x) + log2(x)")[1]


@pytest.mark.parametrize("expr", ["sqrt(x**2)", "(x**2)**(1/2)", "log(x*y)", "log(x**y)"])
def test_branch_cut_diagnostic(expr):
    assert "branch_cut_assumption" in codes(inspect_expression(expr)[1])
    positive = [Assumption(name=name, domain="positive") for name in ("x", "y")]
    assert "branch_cut_assumption" not in codes(inspect_expression(expr, positive)[1])


@pytest.mark.parametrize("expr", ["x + (", "x.__class__", "(lambda: 42)()", "print('not math')"])
def test_invalid_syntax_is_rejected(expr):
    _, notes = inspect_expression(expr)
    assert [note.code for note in notes] == ["unparsed_syntax"]
    assert notes[0].severity == "error"


def test_noncommuting_exponentials(python_worker):
    lhs, rhs = "exp(A+B)", "exp(A)*exp(B)"
    assert "noncommutative_ambiguity" in codes(inspect_expression(f"{lhs} == {rhs}")[1])
    result = python_worker.verify_claim(lhs, rhs)
    assert result.ok and result.agreement == "refuted", result
    example = result.counterexamples[0]
    assert example.domain == "matrix"
    a, b = (sp.sympify(example.assignment[key], locals={"Matrix": sp.Matrix}) for key in ("A", "B"))
    assert a.shape == b.shape == (2, 2)
    assert a*b != b*a
    assert (a + b).exp() != a.exp()*b.exp()
    scalar = [Assumption(name=key, domain="real") for key in ("A", "B")]
    result = python_worker.verify_claim(lhs, rhs, assumptions=scalar)
    assert result.agreement == "agreed", result
    assert "noncommutative_ambiguity" not in codes(result.diagnostics)


def test_commutator_retains_symbols_for_matrix_probe(python_worker):
    assumptions, notes = inspect_expression("Commutator(A, B)")
    assert [item.name for item in assumptions] == ["A", "B"]
    assert "noncommutative_ambiguity" in codes(notes)
    result = python_worker.verify_claim("Commutator(A, B)", "0")
    assert result.agreement == "refuted" and result.counterexamples[0].domain == "matrix", result


def test_square_root_identity_needs_domain(python_worker):
    result = python_worker.verify_claim("sqrt(x**2)", "x")
    assert result.ok and result.agreement == "refuted", result
    assert "branch_cut_assumption" in codes(result.diagnostics)
    assert result.counterexamples[0].assignment == {"x": "-2"}
    assert result.counterexamples[0].domain == "negative_real"
    positive = [Assumption(name="x", domain="positive")]
    result = python_worker.verify_claim("sqrt(x**2)", "x", assumptions=positive)
    assert result.ok and result.agreement == "agreed", result
    assert not result.counterexamples


def test_sum_of_squares(python_worker):
    lhs = "Sum(k**2, (k, 1, n))"
    result = python_worker.verify_claim(lhs, "n*(n+1)*(2*n+1)/2")
    assert result.ok and result.agreement == "refuted", result
    assert result.counterexamples[0].assignment["n"] in {"1", "2"}
    result = python_worker.verify_claim(lhs, "n*(n+1)*(2*n+1)/6")
    assert result.ok and result.agreement == "agreed", result
    assert [assumption.name for assumption in result.assumptions] == ["n"]


def test_verification_modes_and_boundary(python_worker):
    result = python_worker.verify_claim("cos(x)", "sin(x) + 3", kind="antiderivative", variable="x")
    assert result.agreement == "agreed", result
    result = python_worker.verify_claim("Eq(Derivative(y(x), x), y(x))", "exp(x)", kind="ode")
    assert result.agreement == "agreed", result
    result = python_worker.verify_claim("Derivative(y(x), x) - y(x)", "exp(2*x)", kind="ode")
    assert result.agreement == "refuted", result
    result = python_worker.verify_claim("x**2", "0", relation=">")
    assert result.agreement == "refuted", result
    assert result.counterexamples[0].assignment == {"x": "0"}
    result = python_worker.verify_claim("x**2", "0", relation=">=", assumptions=[Assumption(name="x", domain="real")])
    assert result.agreement == "agreed", result


def test_namespace_and_execution_receipts(python_worker):
    first = python_worker.eval_code("import os\nx = 999\nprint(x)\nresult = os.getpid()\nFalse")
    assert first.ok and first.stdout == "999\n", first
    second = python_worker.eval_code("(__import__('os').getpid(), 'x' in globals())")
    assert second.ok and second.result == f"({first.result}, False)", second
    third = python_worker.eval_code("sp.sqrt(inputs['n'])", inputs={"n": 2})
    assert third.ok and third.result == "sqrt(2)" and third.latex == r"\sqrt{2}", third
    error = python_worker.eval_code("x")
    assert not error.ok and "NameError" in error.error


def test_worker_timeout_kills_entire_process_group(python_worker, tmp_path):
    warm = python_worker.eval_code("__import__('os').getpid()")
    assert warm.ok, warm
    old_pid = int(warm.result)
    pid_file = tmp_path / "child.pid"
    start = time.monotonic()
    run = python_worker.eval_code(
        "import subprocess, sys\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-I', '-c', "
        "'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'])\n"
        "Path(inputs['path']).write_text(str(child.pid))\n"
        "while True: pass",
        inputs={"path": str(pid_file)}, timeout_s=0.8,
    )
    elapsed = time.monotonic() - start
    assert not run.ok and "timed out" in run.error and elapsed < 3, (elapsed, run)
    assert_pid_gone(old_pid)
    assert_pid_gone(int(pid_file.read_text()))
    fresh = python_worker.eval_code("(__import__('os').getpid(), 6*7)")
    assert fresh.ok and fresh.result.endswith(", 42)") and fresh.result != f"({old_pid}, 42)", fresh


def test_idle_worker_exits_and_can_restart():
    worker = PythonComputeWorker(idle_timeout_s=0.15)
    try:
        run = worker.eval_code("__import__('os').getpid()")
        assert run.ok, run
        assert_pid_gone(int(run.result))
        again = worker.eval_code("__import__('os').getpid()")
        assert again.ok and again.result != run.result, again
    finally:
        worker.close()


def test_plots_save_without_overwriting(python_worker, tmp_path):
    path = tmp_path / "figure-1.png"
    path.write_bytes(b"existing")
    run = python_worker.eval_code(
        "import matplotlib.pyplot as plt\nfig, ax = plt.subplots()\n"
        "ax.plot([0, 1, 2], [0, 1, 4], linewidth=2)\n"
        "ax.set(xlabel='Input', ylabel='Squared input')",
        artifact_dir=tmp_path, timeout_s=60,  # Cold font-cache creation on macOS can exceed 20 seconds.
    )
    assert run.ok and run.details["artifacts"] == [str(tmp_path / "figure-1-2.png")], run
    assert path.read_bytes() == b"existing"
    assert (tmp_path / "figure-1-2.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    empty = python_worker.eval_code("42", artifact_dir=tmp_path)
    assert empty.ok and empty.details["artifacts"] == [], empty


def test_invertible_symmetric_positive_definite_matrix(python_worker):
    result = python_worker.analyze_matrix([["2", "1"], ["1", "2"]])
    assert result.ok and result.agreement == "agreed", result
    exact, numeric = [run.details for run in result.runs]
    assert exact["shape"] == [2, 2] and exact["rank"] == 2 and exact["det"] == "3"
    assert exact["trace"] == "4" and exact["charpoly"] == "lambda**2 - 4*lambda + 3"
    assert exact["eigenvalues"] == {"1": 1, "3": 1} and exact["symmetric"] and exact["hermitian"]
    assert exact["inverse"] == "Matrix([[2/3, -1/3], [-1/3, 2/3]])"
    assert numeric["positive_definite"] is True
    assert numeric["singular_values"] == pytest.approx([3, 1])
    assert numeric["condition_number"] == pytest.approx(3)


def test_singular_matrix_with_pseudoinverse(python_worker):
    result = python_worker.analyze_matrix([[1, 2], [2, 4]])
    assert result.ok and result.agreement == "agreed", result
    exact, numeric = [run.details for run in result.runs]
    assert exact["det"] == "0" and "inverse" not in exact
    assert any(note.code == "singular_matrix" and note.severity == "warning" for note in result.diagnostics)
    assert numeric["pinv"][0] == pytest.approx([0.04, 0.08])
    assert numeric["pinv"][1] == pytest.approx([0.08, 0.16])


def test_ill_conditioned_and_ragged_matrices(python_worker):
    result = python_worker.analyze_matrix([[1, 0], [0, "1/1000000000000"]])
    assert result.ok and "ill_conditioned_matrix" in codes(result.diagnostics), result
    result = python_worker.analyze_matrix([[1, 2], [3]])
    assert not result.ok and result.agreement == "failed", result
    assert result.diagnostics[0].severity == "error" and "rectangular" in result.diagnostics[0].message


def test_executable_discovery_prefers_explicit_and_configured(tmp_path):
    def executable(path):
        path.parent.mkdir(exist_ok=True)
        path.write_text("#!/bin/sh\nexit 1\n")
        path.chmod(0o700)
        return str(path)

    path_sage = executable(tmp_path / "bin" / "sage")
    env_sage = executable(tmp_path / "configured-sage")
    explicit = executable(tmp_path / "explicit-sage")
    fricas = executable(tmp_path / "brew" / "fricas")
    env = {"MP_COMPUTE_SAGE_BIN": env_sage, "PATH": str(tmp_path / "bin"), "MACTRL_BREW_PREFIX": str(tmp_path)}
    assert find_sage_executable(explicit, env=env) == explicit
    assert find_sage_executable(env=env) == env_sage
    assert find_sage_executable(env={"PATH": env["PATH"]}) == path_sage
    assert find_fricas_executable(fricas, env=env) == fricas
    brew_fricas = executable(tmp_path / "bin" / "fricas")
    assert find_fricas_executable(env={"PATH": str(tmp_path / "empty"), "MACTRL_BREW_PREFIX": str(tmp_path)}) == brew_fricas


def test_real_sage_and_fricas(sage_worker):
    status = sage_worker.status()
    assert status["available"] and not status["running"]
    assert status["fricas_available"], "Sage is installed but FriCAS is missing"
    pid_run = sage_worker.eval_sage("import os\nx = 999\nprint(x)\nos.getpid()")
    assert pid_run.ok and pid_run.stdout == "999\n", pid_run
    pid = int(pid_run.result)
    direct = sage_worker.eval_sage("integrate(exp(x^2), x, algorithm='fricas')")
    assert direct.ok and "erfi(x)" in direct.result and direct.latex, direct
    check = sage_worker.cross_check_integral("exp(x^2)")
    assert check.ok and check.result == direct.result, check
    derivative = sage_worker.eval_sage("diff(sin(x)^2, x)")
    assert derivative.ok and "sin(x)" in derivative.result and "cos(x)" in derivative.result, derivative
    eigenvalues = sage_worker.eval_sage("sorted(matrix(QQ, [[2, 1], [1, 2]]).eigenvalues())")
    assert eigenvalues.ok and eigenvalues.result == "[1, 3]", eigenvalues
    plain_python = sage_worker.eval_sage("2^3", preparse=False)
    assert plain_python.ok and plain_python.result == "1", plain_python
    assert sage_worker.status()["running"]
    children = tree_descendants(pid, process_table())
    sage_worker.close()
    assert not sage_worker.status()["running"]
    assert_pid_gone(pid)
    for child, _ in children:
        assert_pid_gone(child)
