"""MathLive / LaTeX normalization and safe 2D graph specification builder."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
import re
from typing import Any, Literal

import sympy as sp

from .models import Counterexample

_MATRIX_ENV_RE = re.compile(
    r"^\s*(?:\\left\s*[\[\(\|\{]\s*)?"
    r"\\begin\{(bmatrix|pmatrix|matrix|Bmatrix|vmatrix|Vmatrix|smallmatrix|array)\}"
    r"(?:\{[^}]*\})?"
    r"(?P<body>[\s\S]*?)"
    r"\\end\{\1\}"
    r"(?:\s*\\right\s*[\]\)\|\}])?\s*$"
)
_KNOWN_FUNCS = (
    "arcsin", "arccos", "arctan", "asinh", "acosh", "atanh",
    "sinh", "cosh", "tanh", "sin", "cos", "tan", "cot", "sec", "csc",
    "exp", "ln", "log", "sqrt", "abs", "Abs", "floor", "ceiling", "sign",
)
_FUNC_RENAME = {
    "arcsin": "asin",
    "arccos": "acos",
    "arctan": "atan",
    "abs": "Abs",
}
_JS_SAFE_FUNCS = {
    "sin", "cos", "tan", "asin", "acos", "atan",
    "sinh", "cosh", "tanh", "exp", "log", "sqrt", "abs", "floor", "ceil", "sign",
}
_UNICODE_MAP = (
    ("−", "-"),
    ("–", "-"),
    ("×", "*"),
    ("·", "*"),
    ("÷", "/"),
    ("≤", "<="),
    ("≥", ">="),
    ("≠", "!="),
    ("π", " pi "),
    ("∞", " oo "),
    ("√", "sqrt"),
)
_CURVE_COLORS = ("#58a6ff", "#f78166", "#3fb950", "#d2a8ff")


def _strip_outer_math(text: str) -> str:
    s = text.strip()
    for left, right in (("$$", "$$"), (r"\[", r"\]"), (r"\(", r"\)"), ("$", "$")):
        if s.startswith(left) and s.endswith(right) and len(s) >= len(left) + len(right):
            s = s[len(left):-len(right)].strip()
            break
    s = re.sub(r"\\(?:displaystyle|textstyle|scriptstyle|scriptscriptstyle)(?![A-Za-z])", " ", s)
    s = re.sub(r"\\placeholder(?:\[[^\]]*\])?\{[^}]*\}", "", s)
    return s.strip()


def _skip_ws(text: str, pos: int) -> int:
    while pos < len(text) and text[pos].isspace():
        pos += 1
    return pos


def _read_group(text: str, pos: int) -> tuple[str, int]:
    """Read one LaTeX argument: either `{...}` balanced braces, `\\cmd`, or a single token."""
    pos = _skip_ws(text, pos)
    if pos >= len(text):
        return "", pos
    if text[pos] == "{":
        depth = 0
        start = pos + 1
        i = pos
        while i < len(text):
            ch = text[i]
            if ch == "\\" and i + 1 < len(text):
                i += 2
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start:i], i + 1
            i += 1
        return text[start:], len(text)
    if text[pos] == "\\":
        m = re.match(r"\\[A-Za-z]+|\\.", text[pos:])
        if m:
            return m.group(0), pos + len(m.group(0))
    return text[pos], pos + 1


def _read_delimited(text: str, pos: int, open_ch: str, close_ch: str) -> tuple[str, int] | None:
    pos = _skip_ws(text, pos)
    if pos >= len(text) or text[pos] != open_ch:
        return None
    depth = 0
    start = pos + 1
    i = pos
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            i += 2
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[start:i], i + 1
        i += 1
    return None


def _replace_fracs(text: str) -> str:
    """Replace `\\frac{a}{b}` (and derivative operators `\\frac{d}{dx}(...)`) with safe forms."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        m = re.match(r"\\(?:d|t)?frac(?![A-Za-z])", text[i:])
        if not m:
            out.append(text[i])
            i += 1
            continue
        after = i + len(m.group(0))
        num, p1 = _read_group(text, after)
        den, p2 = _read_group(text, p1)
        num_clean = re.sub(r"\\(?:mathrm|operatorname|text)\{([A-Za-z]+)\}", r"\1", num).strip()
        den_clean = re.sub(r"\\(?:mathrm|operatorname|text)\{([A-Za-z]+)\}", r"\1", den).strip()
        deriv_m = re.fullmatch(r"d(?:\^\{?(\d+)\}?)?", num_clean)
        dvar_m = re.fullmatch(r"d\s*([A-Za-z])(?:\^\{?(\d+)\}?)?", den_clean)
        if deriv_m and dvar_m:
            order = int(deriv_m.group(1) or dvar_m.group(2) or "1")
            var = dvar_m.group(1)
            p_body = _skip_ws(text, p2)
            paren = _read_delimited(text, p_body, "(", ")")
            if paren is not None:
                body, p_end = paren
            else:
                body, p_end = text[p_body:].strip(), n
            body_conv = _replace_fracs(body)
            if order > 1:
                out.append(f"Derivative(({body_conv}), ({var}, {order}))")
            else:
                out.append(f"Derivative(({body_conv}), {var})")
            i = p_end
            continue
        out.append(f"(({_replace_fracs(num)})/({_replace_fracs(den)}))")
        i = p2
    return "".join(out)


def _replace_sqrts(text: str) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text.startswith(r"\sqrt", i) and (i + 5 == n or not text[i + 5].isalpha()):
            p = _skip_ws(text, i + 5)
            root_deg: str | None = None
            if p < n and text[p] == "[":
                bracket = _read_delimited(text, p, "[", "]")
                if bracket is not None:
                    root_deg, p = bracket
            arg, p2 = _read_group(text, p)
            arg_conv = _replace_sqrts(arg)
            if root_deg is not None:
                out.append(f"(({arg_conv})**(1/({_replace_sqrts(root_deg)})))")
            else:
                out.append(f"sqrt({arg_conv})")
            i = p2
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _replace_abs_bars(text: str) -> str:
    """Replace `\\left|...\\right|` and `\\abs{...}` with `Abs(...)`."""
    s = text
    while True:
        idx = s.find(r"\abs")
        if idx < 0:
            break
        arg, end = _read_group(s, idx + 4)
        s = s[:idx] + f"Abs({arg})" + s[end:]
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        if s.startswith(r"\left|", i):
            depth = 1
            j = i + 6
            while j < n and depth > 0:
                if s.startswith(r"\left|", j):
                    depth += 1
                    j += 6
                elif s.startswith(r"\right|", j):
                    depth -= 1
                    if depth == 0:
                        break
                    j += 7
                else:
                    j += 1
            if depth == 0:
                inner = _replace_abs_bars(s[i + 6:j])
                out.append(f"Abs({inner})")
                i = j + 7
                continue
        out.append(s[i])
        i += 1
    return "".join(out)


def _read_sub_sup(text: str, pos: int) -> tuple[str | None, str | None, int]:
    sub: str | None = None
    sup: str | None = None
    p = _skip_ws(text, pos)
    for _ in range(2):
        p = _skip_ws(text, p)
        if p < len(text) and text[p] == "_" and sub is None:
            sub, p = _read_group(text, p + 1)
        elif p < len(text) and text[p] == "^" and sup is None:
            sup, p = _read_group(text, p + 1)
        else:
            break
    return sub, sup, p


def _strip_tex_wrappers(text: str) -> str:
    s = re.sub(r"\\(?:left|right)\s*([\(\)\[\]\{\}\|])", r"\1", text)
    s = re.sub(r"\\(?:left|right)\s*\\([\{\}\|])", r"\1", s)
    s = re.sub(r"\\(?:left|right)\s*\.", "", s)
    s = re.sub(r"\\(?:,|;|:|!|quad|qquad|\s)", " ", s)
    s = re.sub(r"\\(?:mathrm|operatorname|text|mathbf|mathit|mathbb)\{([^{}]+)\}", r"\1", s)
    return s


def _convert_calculus_prefix(text: str) -> str | None:
    """Convert top-level `\\int`, `\\sum`, `\\prod`, or `\\lim` expressions."""
    s = text.strip()
    if re.match(r"^\\int(?![A-Za-z])", s):
        sub, sup, p = _read_sub_sup(s, 4)
        rest = _strip_tex_wrappers(s[p:]).strip()
        diff_m = re.search(r"(?:^|[\s\)\}\dA-Za-z])d\s*([A-Za-z])\s*$", rest)
        if diff_m:
            var = diff_m.group(1)
            cut = diff_m.start()
            if cut < len(rest) and rest[cut] != "d":
                cut += 1
            body = rest[:cut].strip()
        else:
            var = "x"
            body = rest
        body_norm = latex_to_compute(body) if body else "1"
        if sub is not None and sup is not None:
            lo = latex_to_compute(sub)
            hi = latex_to_compute(sup)
            return f"Integral(({body_norm}), ({var}, ({lo}), ({hi})))"
        return f"Integral(({body_norm}), {var})"

    m_big = re.match(r"^\\(sum|prod)(?![A-Za-z])", s)
    if m_big:
        op_name = "Sum" if m_big.group(1) == "sum" else "Product"
        sub, sup, p = _read_sub_sup(s, len(m_big.group(0)))
        body = s[p:].strip()
        if sub and "=" in sub and sup is not None:
            var, _, lo_raw = sub.partition("=")
            var_clean = var.strip()
            lo = latex_to_compute(lo_raw)
            hi = latex_to_compute(sup)
            body_norm = latex_to_compute(body)
            return f"{op_name}(({body_norm}), ({var_clean}, ({lo}), ({hi})))"

    if re.match(r"^\\lim(?![A-Za-z])", s):
        sub, _, p = _read_sub_sup(s, 4)
        body = s[p:].strip()
        if sub:
            arrow = re.search(r"\\to|\\rightarrow|->", sub)
            if arrow:
                var = _strip_tex_wrappers(sub[:arrow.start()]).strip()
                target = latex_to_compute(sub[arrow.end():].strip())
                body_norm = latex_to_compute(body)
                return f"Limit(({body_norm}), {var}, ({target}))"
    return None


def _replace_latex_funcs(text: str) -> str:
    """Convert `\\sin^2(x)`, `\\log_2(x)`, `\\sin x` into clean Python-style calls."""
    pattern = re.compile(r"\\(" + "|".join(_KNOWN_FUNCS) + r")(?![A-Za-z])")
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        m = pattern.search(text, i)
        if not m:
            out.append(text[i:])
            break
        out.append(text[i:m.start()])
        raw_fn = m.group(1)
        fn = _FUNC_RENAME.get(raw_fn, raw_fn)
        p = m.end()
        base: str | None = None
        power: str | None = None
        p_ws = _skip_ws(text, p)
        if p_ws < n and text[p_ws] == "_" and raw_fn == "log":
            base, p = _read_group(text, p_ws + 1)
            p_ws = _skip_ws(text, p)
        if p_ws < n and text[p_ws] == "^":
            power, p = _read_group(text, p_ws + 1)
            p_ws = _skip_ws(text, p)
        paren = _read_delimited(text, p_ws, "(", ")")
        if paren is not None:
            arg_raw, p_end = paren
            arg = _replace_latex_funcs(arg_raw)
            call = f"log({arg}, {base})" if base else f"{fn}({arg})"
            if power is not None:
                call = f"({call})**({power})"
            out.append(f" {call}")
            i = p_end
            continue
        # Bare argument such as `\sin x`, `\cos 2x`, `\exp(-x)`, or `\ln x`
        bare = re.match(r"([+-]?(?:\d+(?:\.\d+)?\s*)?(?:\\[A-Za-z]+|[A-Za-z])(?:\s*\^\s*(?:\{[^}]+\}|[+-]?\w))?)", text[p_ws:])
        if bare:
            arg = bare.group(1)
            call = f"log({arg}, {base})" if base else f"{fn}({arg})"
            if power is not None:
                call = f"({call})**({power})"
            out.append(f" {call}")
            i = p_ws + len(arg)
            continue
        out.append(f" {fn}")
        i = p
    return "".join(out)


def _replace_braced_powers(text: str) -> str:
    """Replace `^{...}` with `**(...)` and bare `^` with `**`."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "^":
            p = _skip_ws(text, i + 1)
            if p < n and text[p] == "{":
                grp, p2 = _read_group(text, p)
                out.append(f"**({_replace_braced_powers(grp)})")
                i = p2
                continue
            out.append("**")
            i += 1
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _insert_implicit_mul(text: str) -> str:
    """Insert `*` for unambiguous implicit multiplication (`2x`, `2(x+1)`, `)(`, `)sin(`, `x sin(`)."""
    fn_alt = "|".join(sorted({*_KNOWN_FUNCS, *_FUNC_RENAME.values(), "Abs", "Integral", "Derivative", "Sum", "Product", "Limit"}))
    s = text
    # Number immediately followed by letter or `(` (avoid scientific notation like `1e-5` / `1e+5` / `1e5`).
    s = re.sub(r"(\d)\s*(?=\()", r"\1*", s)
    s = re.sub(r"(\d)(?=[A-Za-z])(?!(?:[eE][+-]?\d))", r"\1*", s)
    # `)` followed by `(`, digit, or identifier
    s = re.sub(r"\)\s*(?=[\(\dA-Za-z])", ")*", s)
    # Identifier/number separated by whitespace from known function call: `x sin(x)` or `x**2 sin(x)` or `2 sin(x)`
    s = re.sub(rf"(\b(?:[A-Za-z0-9_]+))\s+(?=(?:{fn_alt})\s*\()", r"\1*", s)
    # Constant `pi` / `E` followed by whitespace and identifier/number: `pi x`
    s = re.sub(r"\b(pi|E)\s+(?=[A-Za-z0-9\(])", r"\1*", s)
    # Standalone single-letter variables separated by whitespace: `x y`, `A B`
    s = re.sub(r"(?<![A-Za-z0-9_])([A-Za-z])\s+(?=[A-Za-z](?![A-Za-z0-9_\(]))", r"\1*", s)
    return s


_CAS_COMMANDS = frozenset({
    "solve", "factor", "expand", "simplify", "series", "limit",
    "diff", "integrate", "rref", "det", "inv", "eig", "plot",
})


def _replace_binoms(text: str) -> str:
    """Replace `\\binom{n}{k}` / `\\choose` with `binomial((n), (k))`."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        m = re.match(r"\\(?:d|t)?binom(?![A-Za-z])", text[i:])
        if not m:
            out.append(text[i])
            i += 1
            continue
        top, p1 = _read_group(text, i + len(m.group(0)))
        bot, p2 = _read_group(text, p1)
        out.append(f"binomial(({_replace_binoms(top)}), ({_replace_binoms(bot)}))")
        i = p2
    return "".join(out)


def _replace_factorials(text: str) -> str:
    """Replace postfix factorial `n!` / `5!` / `(n+1)!` (excluding `!=`) with `factorial(...)`."""
    s = text
    i = 0
    while i < len(s):
        if s[i] == "!" and (i + 1 >= len(s) or s[i + 1] != "="):
            j = i - 1
            while j >= 0 and s[j].isspace():
                j -= 1
            if j < 0:
                i += 1
                continue
            if s[j] == ")":
                depth = 0
                k = j
                while k >= 0:
                    if s[k] == ")":
                        depth += 1
                    elif s[k] == "(":
                        depth -= 1
                        if depth == 0:
                            break
                    k -= 1
                if depth == 0:
                    start = k
                    inner = s[start:j + 1]
                    rep = f"factorial{inner}"
                    s = s[:start] + rep + s[i + 1:]
                    i = start + len(rep)
                    continue
            else:
                k = j
                while k >= 0 and (s[k].isalnum() or s[k] == "_"):
                    k -= 1
                start = k + 1
                if start <= j:
                    atom = s[start:j + 1]
                    rep = f"factorial({atom})"
                    s = s[:start] + rep + s[i + 1:]
                    i = start + len(rep)
                    continue
        i += 1
    return s


def parse_cas_command(text: str) -> tuple[str, list[str]] | None:
    """Parse a top-level CAS call such as `solve(x^2-1=0, x)` or `rref(\\begin{bmatrix}...\\end{bmatrix})`."""
    s = _strip_outer_math(text)
    if not s:
        return None
    s = re.sub(r"^\\(?:operatorname|mathrm|text)\{([A-Za-z]+)\}", r"\1", s).strip()
    m = re.match(r"^([A-Za-z]+)\s*(?:\\left\s*)?\(", s)
    if not m:
        return None
    cmd = m.group(1).lower()
    if cmd not in _CAS_COMMANDS:
        return None
    body_start = m.end() - 1
    # Normalize matching outer `\left( ... \right)` before balanced scan.
    rest = s[body_start:]
    if rest.endswith(r"\right)"):
        rest = rest[:-7] + ")"
    grp = _read_delimited(rest, 0, "(", ")")
    if grp is None:
        return None
    inner, end_pos = grp
    if rest[end_pos:].strip():
        return None
    args = [arg.strip() for arg in _split_top_level_commas(inner) if arg.strip()]
    if not args:
        return None
    return cmd, args


def latex_to_compute(text: str) -> str:
    """Translate MathLive / standard LaTeX into safe SymPy/Python math syntax."""
    s = _strip_outer_math(text)
    if not s:
        return ""
    for src, dst in _UNICODE_MAP:
        s = s.replace(src, dst)
    calculus = _convert_calculus_prefix(s)
    if calculus is not None:
        return calculus
    s = _replace_abs_bars(s)
    s = _strip_tex_wrappers(s)
    s = _replace_binoms(s)
    s = _replace_fracs(s)
    s = _replace_sqrts(s)
    s = _replace_latex_funcs(s)
    s = re.sub(r"\\pi(?![A-Za-z])", " pi ", s)
    s = re.sub(r"\\infty(?![A-Za-z])", " oo ", s)
    s = re.sub(r"\\(?:cdot|times)(?![A-Za-z])", " * ", s)
    s = re.sub(r"\\div(?![A-Za-z])", " / ", s)
    s = re.sub(r"\\(?:leq|le)(?![A-Za-z])", " <= ", s)
    s = re.sub(r"\\(?:geq|ge)(?![A-Za-z])", " >= ", s)
    s = re.sub(r"\\(?:neq|ne)(?![A-Za-z])", " != ", s)
    # Replace standalone Euler `e^{...}` or `e^...` (only before `^` or `**` so variable `e` stays safe elsewhere).
    s = re.sub(r"(?<![A-Za-z0-9_])e(?=\s*(?:\^|\*\*))", "E", s)
    s = _replace_braced_powers(s)
    # Remaining lone braces from grouping like `{x+1}` -> `(x+1)`
    s = s.replace("{", "(").replace("}", ")")
    s = _replace_factorials(s)
    s = _insert_implicit_mul(s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def parse_latex_matrix(text: str) -> list[list[str]] | None:
    """Parse a LaTeX matrix environment or nested `[[...]]` literal into normalized cell strings."""
    s = _strip_outer_math(text)
    if not s:
        return None
    m = _MATRIX_ENV_RE.match(s)
    if m:
        body = m.group("body").strip()
        if not body:
            return None
        raw_rows = re.split(r"\\\\(?:\s*\[[^\]]*\])?", body)
        rows: list[list[str]] = []
        for raw_row in raw_rows:
            cleaned = raw_row.strip()
            if not cleaned:
                continue
            cells = [latex_to_compute(cell.strip()) for cell in cleaned.split("&")]
            if any(not cell for cell in cells):
                return None
            rows.append(cells)
        if not rows or any(len(r) != len(rows[0]) for r in rows):
            return None
        return rows
    if s.startswith("[[") and s.endswith("]]"):
        inner = s[1:-1].strip()
        rows_out: list[list[str]] = []
        i = 0
        while i < len(inner):
            i = _skip_ws(inner, i)
            if i < len(inner) and inner[i] == ",":
                i += 1
                continue
            grp = _read_delimited(inner, i, "[", "]")
            if grp is None:
                return None
            row_body, i = grp
            cells = _split_top_level_commas(row_body)
            if not cells or any(not c for c in cells):
                return None
            rows_out.append([latex_to_compute(c) for c in cells])
        if rows_out and all(len(r) == len(rows_out[0]) for r in rows_out):
            return rows_out
    return None


def _split_top_level_commas(text: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    start = 0
    for idx, ch in enumerate(text):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            parts.append(text[start:idx].strip())
            start = idx + 1
    parts.append(text[start:].strip())
    return parts


def _split_top_level_relation_no_matrix(s: str) -> tuple[str, str, str] | None:
    if not s or re.match(r"^\\(?:sum|prod|lim|int)(?![A-Za-z])", s):
        return None
    depth_paren = 0
    depth_brace = 0
    depth_brack = 0
    i = 0
    n = len(s)
    tokens = (
        ("==", "=="),
        ("<=", "<="),
        (">=", ">="),
        (r"\leq", "<="),
        (r"\geq", ">="),
        (r"\le", "<="),
        (r"\ge", ">="),
        ("≤", "<="),
        ("≥", ">="),
        ("=", "=="),
        ("<", "<"),
        (">", ">"),
    )
    while i < n:
        ch = s[i]
        if ch == "(":
            depth_paren += 1
        elif ch == ")":
            depth_paren = max(0, depth_paren - 1)
        elif ch == "{":
            depth_brace += 1
        elif ch == "}":
            depth_brace = max(0, depth_brace - 1)
        elif ch == "[":
            depth_brack += 1
        elif ch == "]":
            depth_brack = max(0, depth_brack - 1)
        elif depth_paren == 0 and depth_brace == 0 and depth_brack == 0:
            if s[i:i + 2] in ("!=", "->"):
                i += 2
                continue
            for raw_tok, norm_rel in tokens:
                if s.startswith(raw_tok, i):
                    if raw_tok.startswith("\\") and i + len(raw_tok) < n and s[i + len(raw_tok)].isalpha():
                        continue
                    lhs = s[:i].strip()
                    rhs = s[i + len(raw_tok):].strip()
                    if lhs and rhs:
                        return lhs, norm_rel, rhs
        i += 1
    return None


def split_top_level_relation(text: str) -> tuple[str, str, str] | None:
    """Split a top-level equation or inequality into `(lhs, relation, rhs)` without breaking subscripts."""
    s = _strip_outer_math(text)
    if not s or parse_latex_matrix(s) is not None:
        return None
    return _split_top_level_relation_no_matrix(s)


ParsedIntentKind = Literal["empty", "cas", "plot", "matrix", "relation", "eval"]


@dataclass(frozen=True, slots=True)
class ParsedComputeInput:
    """Typed classification of a raw MathLive/LaTeX/ASCII input for ``inspect`` and ``quick_compute``."""

    kind: ParsedIntentKind
    raw: str
    mode: str = "auto"
    command: str = ""
    args: tuple[str, ...] = ()
    matrix: tuple[tuple[str, ...], ...] | None = None
    lhs: str = ""
    relation: str = ""
    rhs: str = ""


def parse_input(raw: str, rhs: str | None = None, mode: str = "auto", *, relation: str = "==") -> ParsedComputeInput:
    """Classify raw math input once with precedence ``CAS > matrix > top-level relation > eval``."""
    left, right = (raw or "").strip(), (rhs or "").strip() if rhs is not None else ""
    if not left:
        return ParsedComputeInput("empty", "", mode)
    if right:
        return ParsedComputeInput("relation", left, mode, lhs=left, relation=relation or "==", rhs=right)
    if (cas := parse_cas_command(left)) is not None:
        return ParsedComputeInput("plot" if cas[0] == "plot" else "cas", left, mode, command=cas[0], args=tuple(cas[1]))
    if (mat := parse_latex_matrix(left)) is not None:
        return ParsedComputeInput("matrix", left, mode, matrix=tuple(tuple(r) for r in mat))
    if mode == "matrix":
        return ParsedComputeInput("matrix", left, mode)
    if (split := _split_top_level_relation_no_matrix(_strip_outer_math(left))) is not None:
        return ParsedComputeInput("relation", left, mode, lhs=split[0], relation=split[1], rhs=split[2])
    if mode == "verify":
        return ParsedComputeInput("relation", left, mode, lhs=left, relation="==", rhs="0")
    return ParsedComputeInput("eval", left, mode, lhs=left)


def expr_to_js_math(expr: sp.Expr, var: sp.Symbol) -> str | None:
    """Serialize a 1-variable real SymPy expression to safe JS math syntax in `x`, or return None."""
    if not isinstance(expr, sp.Expr):
        return None
    if expr.has(sp.I, sp.oo, sp.zoo, sp.nan, sp.Integral, sp.Derivative, sp.Sum, sp.Product, sp.Limit, sp.Piecewise):
        return None
    if any(not isinstance(sym, sp.Symbol) for sym in expr.free_symbols):
        return None
    if expr.free_symbols - {var}:
        return None
    normalized = expr.xreplace({var: sp.Symbol("x")})

    def _emit(node: sp.Basic) -> str | None:
        if node is sp.pi:
            return "pi"
        if node is sp.E:
            return "e"
        if node.is_Symbol:
            return "x" if node.name == "x" else None
        if node.is_Number:
            if not node.is_real or not node.is_finite:
                return None
            if node.is_Integer:
                return str(int(node))
            if node.is_Rational:
                return f"({node.p}/{node.q})"
            return f"{float(node):.12g}"
        if isinstance(node, sp.Add):
            parts = [_emit(arg) for arg in node.args]
            if any(p is None for p in parts):
                return None
            return "(" + " + ".join(p for p in parts if p is not None) + ")"
        if isinstance(node, sp.Mul):
            parts = [_emit(arg) for arg in node.args]
            if any(p is None for p in parts):
                return None
            return "(" + " * ".join(p for p in parts if p is not None) + ")"
        if isinstance(node, sp.Pow):
            base, exp = node.args
            if exp == sp.Rational(1, 2):
                b = _emit(base)
                return f"sqrt({b})" if b is not None else None
            if exp == sp.Integer(-1):
                b = _emit(base)
                return f"(1/({b}))" if b is not None else None
            b = _emit(base)
            e = _emit(exp)
            if b is None or e is None:
                return None
            return f"(({b})^({e}))"
        if isinstance(node, sp.Function):
            fname = type(node).__name__.lower()
            if fname == "ceiling":
                fname = "ceil"
            if fname not in _JS_SAFE_FUNCS:
                return None
            args = [_emit(arg) for arg in node.args]
            if any(a is None for a in args):
                return None
            if fname == "log" and len(args) == 2:
                return f"(log({args[0]})/log({args[1]}))"
            if len(args) != 1:
                return None
            return f"{fname}({args[0]})"
        return None

    return _emit(normalized)


_MPC_RE = re.compile(
    r"^(?:mpc|complex)\(\s*(?:real=)?['\"]?([^,'\"\)]+)['\"]?\s*,\s*(?:imag=)?['\"]?([^,'\"\)]+)['\"]?\s*\)$"
)


def _parse_real_float(text: str) -> float | None:
    if not isinstance(text, str):
        return None
    cleaned = text.strip()
    if not cleaned:
        return None
    m = _MPC_RE.fullmatch(cleaned)
    if m is not None:
        try:
            re_v = float(m.group(1))
            im_v = float(m.group(2))
        except ValueError:
            return None
        if abs(im_v) > 1e-9 or not math.isfinite(re_v):
            return None
        return re_v
    try:
        f = float(cleaned)
        return f if math.isfinite(f) else None
    except ValueError:
        pass
    try:
        c = complex(cleaned.replace(" ", "").replace("I", "j"))
        if abs(c.imag) > 1e-9 or not math.isfinite(c.real):
            return None
        return float(c.real)
    except ValueError:
        pass
    try:
        from mpcompute.python_engine import _read_math

        expr, _ = _read_math(cleaned, {}, evaluate=True)
        val = complex(expr.evalf())
        if abs(val.imag) > 1e-9 or not math.isfinite(val.real):
            return None
        return float(val.real)
    except Exception:
        return None


def build_graph_spec(
    curves_in: Sequence[tuple[sp.Expr, str, bool]],
    *,
    var: sp.Symbol,
    title: str = "",
    assumptions: Mapping[str, str] | None = None,
    counterexample: Counterexample | None = None,
    x_bounds: tuple[float, float] | None = None,
) -> dict[str, Any] | None:
    """Build a safe interactive 2D graph payload for one or more 1-variable real SymPy expressions."""
    compiled: list[tuple[str, str, str, bool, Any]] = []
    for idx, (expr, label, dashed) in enumerate(curves_in):
        js_expr = expr_to_js_math(expr, var)
        if js_expr is None:
            return None
        try:
            fn = sp.lambdify(var, expr, modules="math")
        except Exception:
            return None
        color = _CURVE_COLORS[idx % len(_CURVE_COLORS)]
        compiled.append((js_expr, label, color, dashed, fn))
    if not compiled:
        return None

    witness_obj: dict[str, Any] | None = None
    wx: float | None = None
    if counterexample is not None and var.name in counterexample.assignment:
        wx = _parse_real_float(counterexample.assignment[var.name])
        y1 = _parse_real_float(counterexample.lhs)
        y2 = _parse_real_float(counterexample.rhs)
        if wx is not None and y1 is not None and y2 is not None:
            witness_obj = {
                "x": round(wx, 6),
                "y1": round(y1, 6),
                "y2": round(y2, 6),
                "label": f"{var.name} = {wx:g}",
            }

    if x_bounds is not None and math.isfinite(x_bounds[0]) and math.isfinite(x_bounds[1]) and x_bounds[1] > x_bounds[0]:
        span = x_bounds[1] - x_bounds[0]
        pad = max(0.5, span * 0.25)
        x_min, x_max = x_bounds[0] - pad, x_bounds[1] + pad
    elif wx is not None and abs(wx) > 4.0:
        half = max(5.0, abs(wx) * 1.4)
        x_min, x_max = wx - half, wx + half
    else:
        x_min, x_max = -5.0, 5.0

    ys: list[float] = []
    samples_pos_agree = True
    samples_pos_count = 0
    for i in range(121):
        xv = x_min + (i / 120.0) * (x_max - x_min)
        vals_at_x: list[float] = []
        for _, _, _, _, fn in compiled:
            try:
                yv = fn(xv)
                if isinstance(yv, complex):
                    if abs(yv.imag) > 1e-9:
                        continue
                    yv = yv.real
                if isinstance(yv, (int, float)) and math.isfinite(yv) and abs(yv) <= 1e4:
                    ys.append(float(yv))
                    vals_at_x.append(float(yv))
            except Exception:
                continue
        if len(compiled) == 2 and len(vals_at_x) == 2 and xv >= 0.0:
            samples_pos_count += 1
            if abs(vals_at_x[0] - vals_at_x[1]) > 1e-5:
                samples_pos_agree = False

    if witness_obj is not None:
        ys.extend([witness_obj["y1"], witness_obj["y2"]])
    if not ys:
        return None
    ys.sort()
    lo_idx = max(0, int(len(ys) * 0.04))
    hi_idx = min(len(ys) - 1, int(len(ys) * 0.96))
    y_lo, y_hi = ys[lo_idx], ys[hi_idx]
    if witness_obj is not None:
        y_lo = min(y_lo, witness_obj["y1"], witness_obj["y2"])
        y_hi = max(y_hi, witness_obj["y1"], witness_obj["y2"])
    y_span = max(2.0, y_hi - y_lo)
    y_pad = y_span * 0.18
    y_min = round(y_lo - y_pad, 3)
    y_max = round(y_hi + y_pad, 3)
    if y_max - y_min < 2.0:
        mid = (y_min + y_max) / 2.0
        y_min, y_max = round(mid - 1.0, 3), round(mid + 1.0, 3)

    shade_from_x: float | None = None
    domain = (assumptions or {}).get(var.name, "")
    if domain in {"positive", "nonnegative"}:
        shade_from_x = 0.0
    elif (
        witness_obj is not None
        and witness_obj["x"] < 0.0
        and len(compiled) == 2
        and samples_pos_count >= 5
        and samples_pos_agree
    ):
        shade_from_x = 0.0

    curves_out = [
        {
            "expr": js_expr,
            "label": label,
            "short": label[:18],
            "color": color,
            "dashed": dashed,
            **({"dash": [5, 4]} if dashed else {}),
        }
        for js_expr, label, color, dashed, _ in compiled
    ]
    return {
        "title": title,
        "xMin": round(x_min, 3),
        "xMax": round(x_max, 3),
        "yMin": y_min,
        "yMax": y_max,
        "shadeFromX": shade_from_x,
        "curves": curves_out,
        "witness": witness_obj,
    }


__all__ = [
    "ParsedComputeInput",
    "ParsedIntentKind",
    "build_graph_spec",
    "expr_to_js_math",
    "latex_to_compute",
    "parse_cas_command",
    "parse_input",
    "parse_latex_matrix",
    "split_top_level_relation",
]
