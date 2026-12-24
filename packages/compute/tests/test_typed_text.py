"""Typed wording and comments must never pass for computed results."""

from __future__ import annotations

from pathlib import Path

import pytest

from mpcompute.library import ComputeLibrary
from mpcompute.models import ComputeResult, EngineRun
from mpcompute.service import ComputeService
from mpcompute.typed_text import ARGUED, mark_typed, typed_text


def _run(stdout: str = "", result: str = "None", **details: object) -> EngineRun:
    return EngineRun(engine="python", ok=True, stdout=stdout, result=result, details=details)


def _typed(code: str, run: EngineRun) -> list[str]:
    found = typed_text(code, run)
    assert found is not None
    return [run.stdout[start:end] for start, end in found.spans]


def test_a_printed_verdict_next_to_one_small_check_is_named_as_typed() -> None:
    code = ("import sympy as sp\n# step 1: Cauchy-Schwarz gives the factor 6, exact match!\n"
            "a = sp.Rational(1, 8)\nprint('1 - 4a^2 =', 1 - 4*a**2, '>= 1/2?', 1 - 4*a**2 >= sp.Rational(1, 2))\n"
            "print('All constants verified: 5/8 - 1/4 =', sp.Rational(5, 8) - sp.Rational(1, 4), '>= 1/4')\n")
    run = _run("1 - 4a^2 = 15/16 >= 1/2? True\nAll constants verified: 5/8 - 1/4 = 3/8 >= 1/4\n")
    assert _typed(code, run) == ["1 - 4a^2 =", ">= 1/2?", "All constants verified: 5/8 - 1/4 =", ">= 1/4"]
    (note,) = mark_typed(code, run)
    assert note.severity == "info" and note.message.startswith("Computed in this run: 15/16; True; 3/8.")
    assert run.details["typed"] | {"spans": []} == {
        "spans": [], "only": False, "computed": ["15/16", "True", "3/8"], "values": 3, "unproven": 0}


STEPS = ("# D <= 2 eta^2 s G + 2 eta^2 s S\n# |a + b|^2 <= 2|a|^2 + 2|b|^2\n# a = L eta (E - 1) <= 1/8\n"
         "# so 3/4 - x >= 5/8 and 1 + 3x <= 2\n")


@pytest.mark.parametrize("steps, body, stdout, refused", [
    (STEPS, "print('all steps verified:', Fraction(5, 8))", "all steps verified: 5/8\n", True),
    (STEPS, "print('all steps verified')", "all steps verified\n", True),
    (STEPS, "x = 5", "", True),
    (STEPS, "for i in range(6):\n    print(i, i ** 2)", "0 0\n1 1\n2 4\n3 9\n4 16\n5 25\n", False),
    (STEPS, "assert f(1) <= 2\nassert f(2) <= 2\nassert f(3) <= 2\nassert f(4) <= 2", "", False),
    ("# rank of M for n = 16\n# K = 4 terms\n", "print(r)", "61\n", False),
    ("# load the matrix\n# then take its rank\n# and print the result\n# nothing else\n", "print(r)", "61\n", False),
    ('text = """\n# a = 1\n# b = 2\n# c = 3\n# d = 4\n"""\n', "print(len(text))", "28\n", False),
    ('"""\nD <= 2 eta^2 s G\na = 1/8\n3/4 - x >= 5/8\n"""\n', "print(r)", "61\n", True),
    ("", "print('D <= 2 eta^2 G')\nprint('a = 1/8')\nprint('3/4 - x >= 5/8', 'ok')\nprint(r)",
     "D <= 2 eta^2 G\na = 1/8\n3/4 - x >= 5/8 ok\n61\n", True),
    ("", "print(f'kappa=top/min={k}')\nprint(f'n=m={n}')\nprint(f'C=K*n={c}')", "kappa=top/min=3\nn=m=4\nC=K*n=8\n", False),
])
def test_a_script_that_argues_in_comments_is_no_check(steps: str, body: str, stdout: str, refused: bool) -> None:
    notes = mark_typed(steps + body, _run(stdout))
    assert any(note.code == ARGUED and note.severity == "error" for note in notes) is refused
    if refused:
        assert "NOT computed, only written as text:\n- D <= 2 eta^2" in notes[0].message
        assert "has been checked by computation" in notes[0].suggestion.replace("\n", " ")


def test_formulas_in_comments_are_named_even_when_enough_was_computed() -> None:
    (note,) = mark_typed("# F(W) = 0.5 |W|^2\nprint(a, b)", _run("1 2\n"))
    assert note.severity == "info" and note.message.endswith("only written as text:\n- F(W) = 0.5 |W|^2")
    assert "say that you only read them" in note.suggestion
    many = "".join(f"# a{i} = {i}\n" for i in range(20)) + "print('x', k)"
    assert mark_typed(many, _run("x 1\n"))[0].message.endswith("- and 8 more")


@pytest.mark.parametrize("code, stdout, result", [
    ("print('Theorem 1 holds')", "Theorem 1 holds\n", "None"),
    ("msg = 'Theorem 1 holds'\nprint(msg)", "Theorem 1 holds\n", "None"),
    ("def say(text):\n    print(f'[{text}]')\nsay('step 2 holds')", "[step 2 holds]\n", "None"),
    ("for name in ('drift', 'bias'):\n    print('%s: verified' % name)", "drift: verified\nbias: verified\n", "None"),
    ("print('error is {} below {}'.format('far', 0.1))", "error is far below 0.1\n", "None"),
    ("print('loss', 105.5682)", "loss 105.5682\n", "None"),
    ("if True:\n    print('checked')", "checked\n", "None"),
    ("'All steps verified'", "", "'All steps verified'"),
    ("x = 1  # verified", "", "None"),
])
def test_a_run_that_computes_nothing_says_so(code: str, stdout: str, result: str) -> None:
    run = _run(stdout, result)
    (note,) = mark_typed(code, run)
    assert (note.severity, note.code) == ("warning", "nothing_computed")
    assert run.details["typed"]["only"] is True


@pytest.mark.parametrize("code, stdout", [
    ("print('ok' if a == b else 'FAIL')", "ok\n"),
    ("if a == b:\n    print('sides agree')", "sides agree\n"),
    ("print({True: 'agree', False: 'differ'}[a == b])", "agree\n"),
    ("assert a == b\nprint('sides agree')", "sides agree\n"),
    ("print(sp.symbols('x')**2)", "x**2\n"),
])
def test_words_the_program_had_to_choose_count_as_computed(code: str, stdout: str) -> None:
    run = _run(stdout)
    notes = mark_typed("a = b = 1\n" + code, run)
    assert run.details["typed"]["only"] is False and all(note.severity == "info" for note in notes)


def test_typed_numbers_do_not_swallow_longer_computed_ones() -> None:
    run = _run("n=16 r=5 : 0.5 15\n")
    assert _typed("print(f'n={n} r={r}', ':', v, w)\nprint('5')", run) == ["n=", "r=", "5"]


def test_sage_declarations_are_read_and_unreadable_code_is_left_alone() -> None:
    sage = "R.<x> = QQ[]\nf(t) = t^2\nprint('degree', (x^2).degree(), sum([1..3]))"
    assert _typed(sage, _run("degree 2 6\n")) == ["degree"]
    run = _run("degree 2\n")
    assert mark_typed("print('degree' 2 2", run) == [] and "typed" not in run.details


def test_a_saved_plot_is_a_result() -> None:
    for code in ("print('saved')", STEPS + "print('saved')"):
        run = _run("saved\n", artifacts=["/tmp/figure-1.png"])
        assert [(note.severity, note.code) for note in mark_typed(code, run)] == [("info", "typed_text")]


def test_the_engine_reports_it_and_older_records_get_the_mark_when_read(tmp_path: Path) -> None:
    service = ComputeService(root=tmp_path)
    try:
        code = "print('All constants verified')"
        result = service.evaluate(code)
        assert result.ok and result.diagnostics[0].code == "nothing_computed"
        old = service.library.record_receipt(kind="eval", request={"code": code}, result=ComputeResult(
            ok=True, kind="eval", runs=[_run("All constants verified\n")]))
        assert isinstance(service.library, ComputeLibrary)
        argued = service.evaluate(STEPS + "from fractions import Fraction\nprint('all steps verified:', Fraction(5, 8))")
        assert not argued.ok and argued.agreement == "not_checked" and argued.receipt_id
        assert argued.runs[0].stdout == "all steps verified: 5/8\n", "the person can still see what it printed"
        honest = service.evaluate("import sympy as sp\nx = sp.symbols('x')\nprint('diff =', sp.expand((x + 1)**2 - x**2 - 2*x - 1))")
        assert honest.ok and honest.runs[0].details["typed"]["computed"] == ["0"]
        record = service.record(old)
        assert record is not None and record.result.runs[0].details["typed"]["only"] is True
        assert [item.result.ok for item in service.records()] == [True, False, True, True]
        argued_before = service.library.record_receipt(kind="eval", request={"code": STEPS + "print('ok', k)"}, result=ComputeResult(
            ok=True, kind="eval", runs=[_run("ok 1\n")]))
        judged = service.record(argued_before)
        assert judged is not None and not judged.result.ok and judged.result.agreement == "not_checked"
        assert service.record("rcpt_missing") is None
    finally:
        service.close()
