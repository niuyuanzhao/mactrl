"""Check the reported axiom dependencies of a trusted local Lean declaration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
from pathlib import Path
import re

from mpcore.process import ProcessResult, run_argv


_ALLOWED_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
_OUTPUT_LIMIT = 256 * 1024

# Lean's bare identifier character classes (Init.Meta.Defs.isIdFirst/isIdRest).
_LETTER_LIKE = (
    r"À-ÖØ-öø-ſΑ-ΟΡ-΢"
    r"Τ-Ωα-κμ-ϻἀ-῾℀-⅏\U0001d49c-\U0001d59f"
)
_BARE_NAME = (
    rf"[a-zA-Z_{_LETTER_LIKE}]"
    rf"[a-zA-Z_0-9'!?{_LETTER_LIKE}₀-₉ₐ-ₜᵢ-ᵪⱼ]*"
)
_BARE_COMPONENT = re.compile(_BARE_NAME)
_NAME_COMPONENT = rf"(?:{_BARE_NAME}|«[^»\x00-\x1f\x7f\ud800-\udfff]*»)"
_DECLARATION = re.compile(rf"{_NAME_COMPONENT}(?:\.{_NAME_COMPONENT})*")
_ROOT_PREFIX = re.compile(r"^(?:_root_|«_root_»)\.")
# Printed internal names can have numeric components, such as _private.X.0.foo.
_PRINTED_COMPONENT = rf"(?:{_NAME_COMPONENT}|[0-9]+)"
_PRINTED_NAME = rf"{_NAME_COMPONENT}(?:\.{_PRINTED_COMPONENT})*"
_NAME_PART = re.compile(_PRINTED_COMPONENT)
_AXIOM_NAME = re.compile(_PRINTED_NAME)
_AXIOM_REPORT = re.compile(
    rf"'(?P<name>{_PRINTED_NAME})' (?:does not depend on any axioms|"
    rf"depends on axioms:\s*\[\s*(?P<axioms>{_PRINTED_NAME}(?:\s*,\s*{_PRINTED_NAME})*)\s*\])",
)
_HEADER_WHITESPACE = re.compile(r"[ \t\r\n]*")
_BLOCK_COMMENT_DELIMITER = re.compile(r"/-|-/")


@dataclass(frozen=True, slots=True)
class LeanCheckResult:
    """A verification decision, the target's observed axioms, and a static failure reason."""

    verified: bool
    axioms: tuple[str, ...] = ()
    reason: str | None = None


def _skip_header_trivia(source: str, start: int = 0) -> int:
    # Only whitespace and ordinary comments are trivia in a Lean module header.
    while True:
        i = _HEADER_WHITESPACE.match(source, start).end()
        if source.startswith("--", i):
            end = source.find("\n", i + 2)
            if end < 0:
                return len(source)
            start = end + 1
        elif source.startswith("/-", i) and not source.startswith(("/--", "/-!"), i):
            depth = 1
            while depth:
                delimiter = _BLOCK_COMMENT_DELIMITER.search(source, i + 2)
                if delimiter is None:
                    return len(source)
                i = delimiter.start()
                depth += 1 if delimiter[0] == "/-" else -1
            start = i + 2
        else:
            return i


def _canonical_name(name: str) -> str:
    # Strip optional root qualification, but never split dots inside a component.
    parts = _NAME_PART.findall(_ROOT_PREFIX.sub("", name, count=1))
    return ".".join(
        part[1:-1] if part.startswith("«") and _BARE_COMPONENT.fullmatch(part[1:-1]) else part
        for part in parts
    )


def _check_axiom_reports(stdout: bytes, declaration: str, report_line: int) -> LeanCheckResult:
    # `lean --json` writes one UTF-8 diagnostic per line. Only the appended
    # `#print` position supplies dependency evidence; all diagnostics can fail the run.
    at_query: tuple[str, str] | None = None
    query_count = 0
    lean_failed = False
    try:
        for record in stdout.decode("utf-8").split("\n")[:-1]:
            message = json.loads(record)
            if not isinstance(message, dict):
                return LeanCheckResult(False, reason="incomplete_output")
            file_name = message.get("fileName")
            pos = message.get("pos")
            severity = message.get("severity")
            data = message.get("data")
            if (
                not isinstance(file_name, str)
                or not isinstance(pos, dict)
                or type(pos.get("line")) is not int
                or type(pos.get("column")) is not int
                or severity not in ("information", "warning", "error")
                or not isinstance(data, str)
            ):
                return LeanCheckResult(False, reason="incomplete_output")
            lean_failed |= severity == "error"
            if file_name == "<stdin>" and pos["line"] == report_line and pos["column"] == 0:
                query_count += 1
                at_query = severity, data
    except (ValueError, RecursionError):
        return LeanCheckResult(False, reason="incomplete_output")

    if lean_failed:
        return LeanCheckResult(False, reason="lean_failed")
    if at_query is None:
        return LeanCheckResult(False, reason="missing_axiom_report")
    if query_count != 1 or at_query[0] != "information":
        return LeanCheckResult(False, reason="invalid_axiom_report")
    match = _AXIOM_REPORT.fullmatch(at_query[1].strip())
    if match is None or _canonical_name(match["name"]) != declaration:
        return LeanCheckResult(False, reason="invalid_axiom_report")
    axioms = tuple(_canonical_name(name) for name in _AXIOM_NAME.findall(match["axioms"] or ""))
    if len(set(axioms)) != len(axioms):
        return LeanCheckResult(False, reason="invalid_axiom_report")
    if not _ALLOWED_AXIOMS.issuperset(axioms):
        return LeanCheckResult(False, axioms, "disallowed_axioms")
    return LeanCheckResult(True, axioms)


class LeanChecker:
    """Run Lean without a shell, using the caller's local Lean environment.

    The caller must trust the executable, source file, its working directory,
    and imports. Lean elaboration can execute code and emit diagnostics; this
    is not a sandbox or an attestation for untrusted source or toolchains.
    """

    def __init__(
        self, *, runner: Callable[..., ProcessResult] = run_argv, executable: str = "lean"
    ) -> None:
        self._runner = runner
        self._executable = executable

    def verify(
        self, source_path: Path | str, declaration: str, *, timeout: float = 30.0
    ) -> LeanCheckResult:
        """Check a fully qualified name with one appended, scoped ``#print axioms``.

        The source file is not changed, and no Lean build artifact is requested.
        Headers using ``prelude`` are unsupported because they can replace Lean's
        standard axiom environment. Stdin mode may not support sources that
        require their original module name.
        """
        if not isinstance(declaration, str):
            return LeanCheckResult(False, reason="invalid_declaration")
        query_name = _ROOT_PREFIX.sub("", declaration, count=1)
        if not _DECLARATION.fullmatch(query_name):
            return LeanCheckResult(False, reason="invalid_declaration")
        try:
            path = Path(source_path).resolve(strict=True)
            if not path.is_file():
                return LeanCheckResult(False, reason="source_unreadable")
            source = path.read_bytes()
            code = source.decode("utf-8-sig")
        except (OSError, ValueError, RuntimeError):
            return LeanCheckResult(False, reason="source_unreadable")

        header = _DECLARATION.match(code, _skip_header_trivia(code))
        if header and header[0] == "module":
            header = _DECLARATION.match(code, _skip_header_trivia(code, header.end()))
        if header and header[0] == "prelude":
            return LeanCheckResult(False, reason="unsupported_prelude")

        payload = source + (
            "\nset_option pp.fullNames true in\n"
            "set_option pp.privateNames true in\n"
            "set_option pp.universes false in\n"
            f"#print axioms _root_.{query_name}\n"
        ).encode("utf-8")
        try:
            result = self._runner(
                [self._executable, "--stdin", "--json"],
                timeout=timeout,
                max_output_bytes=_OUTPUT_LIMIT,
                cwd=path.parent,
                input_bytes=payload,
            )
        except OSError:
            return LeanCheckResult(False, reason="lean_spawn_failed")
        if result.timed_out:
            return LeanCheckResult(False, reason="lean_timeout")
        if result.returncode != 0:
            return LeanCheckResult(False, reason="lean_failed")
        if result.stderr or len(result.stdout) >= _OUTPUT_LIMIT or (
            result.stdout and not result.stdout.endswith(b"\n")
        ):
            return LeanCheckResult(False, reason="incomplete_output")
        return _check_axiom_reports(result.stdout, _canonical_name(declaration), payload.count(b"\n"))
