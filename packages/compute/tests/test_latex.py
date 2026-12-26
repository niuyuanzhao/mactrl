"""Unit tests for MathLive / LaTeX normalization and 2D graph specification builder."""

from __future__ import annotations

import pytest
import sympy as sp

from mpcompute.latex import (
    build_graph_spec,
    expr_to_js_math,
    latex_to_compute,
    parse_cas_command,
    parse_latex_matrix,
    split_top_level_relation,
)
from mpcompute.models import Counterexample
from mpcompute.python_engine import inspect_expression


@pytest.mark.parametrize(
    ("raw", "expected_contains"),
    [
        (r"\frac{1}{x^2+1}", "/"),
        (r"\sqrt[3]{8}", "**(1/(3))"),
        (r"\left|x - 1\right|", "Abs("),
        (r"\sin^{2}(x) + \cos^{2}(x)", "(sin(x))**(2)"),
        (r"\log_{2}(8)", "log(8, 2)"),
        (r"\int_{0}^{\pi} x^{2}\sin(x)\,dx", "Integral("),
        (r"\int \frac{1}{1+x^2}\,dx", "Integral("),
        (r"\frac{d}{dx}\left(x^3\sin(x)\right)", "Derivative("),
        (r"\frac{d^2}{dx^2}(x^4)", "(x, 2)"),
        (r"\sum_{n=1}^{\infty} \frac{1}{n^2}", "Sum("),
        (r"\lim_{x\to 0}\frac{\sin(x)}{x}", "Limit("),
        (r"e^{x}", "E**(x)"),
        (r"2x + 3(x+1)", "2*x + 3*(x+1)"),
        (r"1e-5 + x", "1e-5 + x"),
        (r"\binom{5}{2}", "binomial((5), (2))"),
        (r"5! + (n+1)!", "factorial(5) + factorial(n+1)"),
    ],
)
def test_latex_to_compute_cases(raw: str, expected_contains: str) -> None:
    converted = latex_to_compute(raw)
    assert expected_contains in converted, (raw, converted)
    _, notes = inspect_expression(converted)
    assert not any(n.severity == "error" for n in notes), (raw, converted, notes)


def test_parse_cas_command_variants() -> None:
    assert parse_cas_command(r"solve(x^2 - 5x + 6 = 0, x)") == ("solve", ["x^2 - 5x + 6 = 0", "x"])
    assert parse_cas_command(r"\operatorname{series}\left(\sin(x), x, 0, 5\right)") == ("series", [r"\sin(x)", "x", "0", "5"])
    assert parse_cas_command(r"rref(\begin{bmatrix}1&2\\3&4\end{bmatrix})") == ("rref", [r"\begin{bmatrix}1&2\\3&4\end{bmatrix}"])
    assert parse_cas_command(r"plot(\sin(x), \cos(x))") == ("plot", [r"\sin(x)", r"\cos(x)"])
    assert parse_cas_command(r"sin(x)") is None
    assert parse_cas_command(r"solve(x) + 1") is None


def test_parse_latex_matrix_variants() -> None:
    assert parse_latex_matrix(r"\begin{bmatrix} 2 & 1 \\ 1 & 2 \end{bmatrix}") == [["2", "1"], ["1", "2"]]
    assert parse_latex_matrix(r"\begin{pmatrix}\frac{1}{2} & -\sqrt{2} \\ 0 & \pi\end{pmatrix}") == [
        ["((1)/(2))", "-sqrt(2)"],
        ["0", "pi"],
    ]
    assert parse_latex_matrix("[[1, 2], [3, 4]]") == [["1", "2"], ["3", "4"]]
    assert parse_latex_matrix(r"\begin{bmatrix} 1 & 2 \\ 3 \end{bmatrix}") is None
    assert parse_latex_matrix(r"x^2 + 1") is None


def test_split_top_level_relation_ignores_subscripts_and_matrices() -> None:
    assert split_top_level_relation(r"\sqrt{x^2} = x") == (r"\sqrt{x^2}", "==", "x")
    assert split_top_level_relation(r"e^{x} \ge 1 + x") == (r"e^{x}", ">=", "1 + x")
    assert split_top_level_relation(r"\sum_{n=1}^{\infty} \frac{1}{n^2}") is None
    assert split_top_level_relation(r"\begin{bmatrix} 1 & 0 \\ 0 & 1 \end{bmatrix}") is None


def test_build_graph_spec_witness_and_non_plottable_rejection() -> None:
    x = sp.Symbol("x")
    assert expr_to_js_math(sp.sqrt(x**2), x) is not None
    assert expr_to_js_math(sp.I * x, x) is None
    assert expr_to_js_math(sp.erf(x), x) is None

    ce = Counterexample(domain="negative_real", assignment={"x": "-2"}, lhs="2", rhs="-2", difference="4")
    spec = build_graph_spec(
        [(sp.sqrt(x**2), "sqrt(x^2)", False), (x, "x", True)],
        var=x,
        title="sqrt(x^2) = x",
        counterexample=ce,
    )
    assert spec is not None
    assert spec["shadeFromX"] == 0.0
    assert spec["witness"] == {"x": -2.0, "y1": 2.0, "y2": -2.0, "label": "x = -2"}
    assert len(spec["curves"]) == 2
    assert spec["curves"][1]["dashed"] is True
    assert spec["curves"][1]["dash"] == [5, 4]


def test_parse_real_float_blocks_code_execution(tmp_path: Path) -> None:
    """_parse_real_float must parse numbers/mpc safely without eval-based sympy.sympify."""
    from mpcompute.latex import _parse_real_float

    sentinel = tmp_path / "pwned"
    payload = f"__import__('pathlib').Path({str(sentinel)!r}).write_text('pwn')"
    assert _parse_real_float(payload) is None
    assert not sentinel.exists()
    assert _parse_real_float("-2.5") == -2.5
    assert _parse_real_float("mpc('1.5', '0.0')") == 1.5
    assert _parse_real_float("sqrt(9)") == 3.0
    assert _parse_real_float("1+2*I") is None
