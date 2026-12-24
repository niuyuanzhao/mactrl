"""Tell what a script computed apart from the words its author typed into it.

A script can print ``"all constants verified"`` without checking anything, and a derivation in its
comments never runs. This module looks for the script's own string constants in what it printed: that
text was typed, whatever is left was computed. A string the program had to choose (``"ok" if x == y else
"FAIL"``, the body of an ``if``) says something about the computation and counts as computed.

Formulas that occur only as prose (comments, bare strings, lines printed without any computed value) are
listed as not computed, and a script that states more of them than it computes values is no check at all.
The wording itself is not judged.
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from collections.abc import Iterator
from dataclasses import dataclass

from .models import DiagnosticNote, EngineRun

_MAX_OUTPUT = 65_536
_FEW = 8
_LISTED = 12
_ARGUMENT = 3  # fewer formulas in prose are ordinary notes
ARGUED = "argued_in_prose"
_PASSES_TEXT_ON = frozenset({"print", "str", "repr", "format", "join", "append", "extend", "insert", "add", "write",
                             "center", "ljust", "rjust", "upper", "lower", "title", "strip", "list", "tuple", "set",
                             "dict", "zip", "enumerate", "sorted", "display"})
_PERCENT = re.compile(r"%(?:\(\w*\))?[-+ #0]*[\d*]*(?:\.[\d*]+)?[a-zA-Z%]")
_RELATION = re.compile(r"[\w)\]}|]\s*(?:<=|>=|==|=>|=|<|>|≤|≥|≈|≡|⇒)\s*[\w(\[{|+\-\\]")
_BRACES = re.compile(r"\{[^{}]*\}")
# Sage declarations that Python cannot parse: generators, symbolic functions and ranges.
_SAGE = ((re.compile(r"\.<[^<>\n]*>(\s*=)"), r"\1"), (re.compile(r"^(\s*\w+)\([\w\s,]*\)(\s*=)(?!=)", re.M), r"\1\2"),
         (re.compile(r"(?<=[\w)])\s*\.\.\s*(?=[\w(])"), ", "), (re.compile(r"(?<=\w)\[\]"), "[0]"))


@dataclass(frozen=True, slots=True)
class TypedText:
    """Where the typed text sits in the output, and what the run itself contributed."""

    spans: tuple[tuple[int, int], ...]
    computed: tuple[str, ...]
    asserts: int
    unproven: tuple[str, ...]


def _parse(code: str) -> ast.Module | None:
    readable = code
    for pattern, replacement in _SAGE:
        readable = pattern.sub(replacement, readable)
    for text in (code, readable):
        try:
            return ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            continue
    return None


def _strings(tree: ast.Module) -> Iterator[str]:
    """Constants that can reach the output unconditionally, cut at their format fields."""
    own = {node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    last = tree.body[-1] if tree.body else None

    def many(nodes: list[ast.AST]) -> Iterator[str]:
        for node in nodes:
            yield from visit(node)

    def visit(node: ast.AST | None) -> Iterator[str]:
        match node:
            case None | ast.Compare() | ast.Assert():
                return
            case ast.Constant(value=str(text)):
                yield text
            case ast.Expr(value=ast.Constant()) if node is not last:
                return  # a docstring
            case ast.JoinedStr(values=parts):
                for part in parts:
                    if isinstance(part, ast.FormattedValue) and isinstance(part.value, ast.Constant):
                        yield str(part.value.value)
                    else:
                        yield from visit(part.value if isinstance(part, ast.FormattedValue) else part)
            case ast.BinOp(left=ast.Constant(value=str(text)), op=ast.Mod(), right=right):
                yield from _PERCENT.split(text)
                yield from visit(right)
            case ast.If(test=test, body=body, orelse=orelse):
                if isinstance(test, ast.Constant):
                    yield from many([*body, *orelse])
            case ast.IfExp(test=test, body=body, orelse=orelse):
                if isinstance(test, ast.Constant):
                    yield from many([body, orelse])
            case ast.BoolOp() | ast.Match() | ast.ExceptHandler() | ast.Subscript():
                return
            case ast.Call(func=func, args=args, keywords=keywords):
                name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
                values = [*args, *(item.value for item in keywords)]
                if name == "format" and isinstance(func, ast.Attribute) and isinstance(func.value, ast.Constant):
                    yield from _BRACES.split(str(func.value.value))
                elif isinstance(func, ast.Attribute):
                    yield from visit(func.value)
                if name in _PASSES_TEXT_ON or name in own:
                    if name in ("print", "format"):
                        yield from (str(item.value) for item in args
                                    if isinstance(item, ast.Constant) and not isinstance(item.value, str))
                    yield from many(values)
                else:  # sp.symbols("x"): the name of a thing, not a sentence
                    yield from many([item for item in values if not isinstance(item, (ast.Constant, ast.JoinedStr))])
            case _:
                yield from many(list(ast.iter_child_nodes(node)))

    yield from visit(tree)


def _matcher(tree: ast.Module) -> re.Pattern[str] | None:
    pieces = {line.strip() for text in _strings(tree) for line in text.splitlines()}
    words = sorted((piece for piece in pieces if re.search(r"\w", piece)), key=len, reverse=True)
    if not words:
        return None
    return re.compile("|".join((r"(?<![\w.])" if re.match(r"\w", word) else "") + re.escape(word)
                               + (r"(?!\w|\.\d)" if re.search(r"\w\Z", word) else "") for word in words))


def _prose_statements(code: str, tree: ast.Module, output: str, spans: tuple[tuple[int, int], ...]) -> list[str]:
    """Lines that state a relation, such as ``E|v|^2 <= 2a + b``, in text that is never evaluated."""
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(code).readline))
    except (tokenize.TokenError, SyntaxError):
        tokens = []
    lines = [token.string.lstrip("#! ") for token in tokens
             if token.type == tokenize.COMMENT and not token.line[:token.start[1]].strip()]
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            lines += node.value.value.splitlines()
    kept, at = "", 0
    for start, end in spans:  # blank out what was typed; a line left without a word shows no computed value
        kept, at = kept + output[at:start] + re.sub(r"[^\n]", " ", output[start:end]), end
    kept += output[at:]
    lines += [line for line, rest in zip(output.splitlines(), kept.splitlines(), strict=False)
              if not re.search(r"\w", rest)]
    return list(dict.fromkeys(line.strip() for line in lines if _RELATION.search(line)))


def typed_text(code: str, run: EngineRun) -> TypedText | None:
    """Split the run's output into typed and computed; ``None`` when the script cannot be read."""
    tree = _parse(code)
    if tree is None:
        return None
    pattern = _matcher(tree)
    output = run.stdout[:_MAX_OUTPUT]
    spans = tuple(match.span() for match in pattern.finditer(output)) if pattern else ()

    def left_over(text: str, taken: tuple[tuple[int, int], ...]) -> list[str]:
        kept, at = [], 0
        for start, end in (*taken, (len(text), len(text))):
            kept += text[at:start].splitlines()
            at = end
        cleaned = (piece.strip(" \t:;,'\"=()|*-_#") if not re.search(r"\d", piece) else piece.strip(" \t:;,'\"=|#")
                   for piece in kept)
        return [piece for piece in cleaned if re.search(r"\w", piece)]

    computed = left_over(output, spans)
    if run.result and run.result != "None":
        computed += left_over(run.result, tuple(m.span() for m in pattern.finditer(run.result)) if pattern else ())
    asserts = sum(isinstance(node, ast.Assert) and not isinstance(node.test, ast.Constant) for node in ast.walk(tree))
    return TypedText(spans, tuple(computed), asserts, tuple(_prose_statements(code, tree, output, spans)))


def mark_typed(code: str, run: EngineRun) -> list[DiagnosticNote]:
    """Record on ``run`` what was typed and what was computed, and say so in at most one note.

    A note with the code :data:`ARGUED` means the run must not count as a check.
    """
    if not run.ok or (found := typed_text(code, run)) is None:
        return []
    values = len(found.computed) + found.asserts
    produced = bool(values or run.details.get("artifacts"))
    few = [value[:120] for value in found.computed] if len(found.computed) <= _FEW else []
    run.details["typed"] = {"spans": [list(span) for span in found.spans], "only": not produced,
                            "computed": few, "values": values, "unproven": len(found.unproven)}
    if produced and not (found.spans or found.unproven):
        return []
    parts = []
    if values:
        shown = "; ".join(few) or (f"{len(found.computed)} values, see the output" if found.computed else "")
        asserted = f"{found.asserts} asserts, none failed" if found.asserts else ""
        parts.append(f"Computed in this run: {'; '.join(filter(None, (shown, asserted)))}.")
    elif not produced:
        parts.append("This run computed nothing: all it printed is text typed in the script." if run.stdout.strip()
                     else "This run produced no value and printed nothing.")
    if found.spans and produced:
        parts.append("The rest of the output is text typed in the script.")
    if found.unproven:
        more = len(found.unproven) - _LISTED
        parts.append("NOT computed, only written as text:" + "".join(
            f"\n- {line[:160]}" for line in found.unproven[:_LISTED]) + (f"\n- and {more} more" if more > 0 else ""))
    if len(found.unproven) >= _ARGUMENT and len(found.unproven) > values and not run.details.get("artifacts"):
        return [DiagnosticNote(severity="error", code=ARGUED, message=(
            "Refused as a check: this script argues in prose and computes almost none of it.\n" + " ".join(parts)),
            suggestion="Write the steps as code and run them again. Until then, no step in this list has been checked "
                       "by computation.")]
    return [DiagnosticNote(
        severity="info" if produced else "warning", code="typed_text" if produced else "nothing_computed",
        message=" ".join(parts), suggestion=(
            "Compute the listed statements, or say that you only read them." if found.unproven
            else "Typed text is no evidence: claim only what the computed values show."))]


__all__ = ["ARGUED", "TypedText", "mark_typed", "typed_text"]
