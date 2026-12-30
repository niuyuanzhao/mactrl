"""Unified Lean 4 verification (file declarations, anti-spoofing snippets) and interactive LSP goal inspection.

Canonical owner of all Lean 4 toolchain interactions:
1. ``LeanChecker``: verify a named declaration in a trusted local file via ``lean --stdin --json``
   and ``#print axioms`` against standard Lean axioms.
2. ``LeanSnippetVerifier``: two-run standalone snippet verification (Run 1 verbatim compile, Run 2
   nonce-gated metaprogram rewriting ``example`` into ``def`` and auditing ``Lean.collectAxioms``),
   plus ``inspect_goal()`` via an on-demand ``lean --server`` LSP session.
3. ``LeanLspClient``: on-demand, process-group-managed ``lean --server`` JSON-RPC client exposing
   ``$/lean/plainGoal``, ``$/lean/plainTermGoal``, and per-file diagnostics with idle auto-reap.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import glob
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import shutil
import stat
import threading
import time
from typing import Any

from mpcore.process import ProcessResult, ResidentChild, ResidentProcess, _leader_is_running, run_argv

from .jobs import ProcessActivity, current_job

STANDARD_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
_ALLOWED_AXIOMS = STANDARD_AXIOMS
_CHECKER_OUTPUT_LIMIT = 256 * 1024
_SNIPPET_OUTPUT_LIMIT = 4 * 1024 * 1024
_DIAGNOSTICS_LIMIT = 16000
_STATUS_TTL_S = 120.0
_LSP_IDLE_TIMEOUT_S = 300.0
_LSP_MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_LSP_HEADER_BYTES = 16 * 1024
_SF_DATALESS = 0x40000000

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

_SORRY_WORD_RE = re.compile(r"\b(sorry|admit)\b")
_AXIOM_HINT_RE = re.compile(
    r"(?m)^\s*(?:@\[[^\]]*\]\s*)?(?:(?:private|protected|noncomputable|unsafe|partial)\s+)*axiom\s+([A-Za-z_][\w'.]*)"
)
_EXAMPLE_RE = re.compile(r"(?<![\w'.])example(?![\w'!?])")
_WARNING_SORRY_RE = re.compile(r"uses ['`]?sorry['`]?", re.I)
_MATHLIB_IMPORT_RE = re.compile(r"(?m)^\s*import\s+Mathlib\b")
_IDENT_CHARS = re.compile(r"[\w'!?Ͱ-Ͽἀ-῿₀-ₜᵢ-ᵪ]")
_EXAMPLE_DEF_NAME = "__axchk_example"

_AXIOM_PRELUDE = """
open Lean Parser Command in
macro_rules
  | `($mods:declModifiers example $sig:optDeclSig $val:declVal) =>
      `($mods:declModifiers def __axchk_example $sig:optDeclSig $val:declVal)
"""

_AXIOM_CHECKER = r"""

open Lean Elab Command in
#eval show CommandElabM Unit from do
  let env ← getEnv
  let mut n := 0
  for (c, _) in env.constants.map₂.toList do
    let axs ← Lean.collectAxioms c
    IO.println s!"@NONCE@\tAX\t{c}\t{"\t".intercalate (axs.toList.map toString)}"
    n := n + 1
  IO.println s!"@NONCE@\tDONE\t{n}"
"""


@dataclass(frozen=True, slots=True)
class LeanCheckResult:
    """A verification decision, the target's observed axioms, and a static failure reason."""

    verified: bool
    axioms: tuple[str, ...] = ()
    reason: str | None = None


def _skip_header_trivia(source: str, start: int = 0) -> int:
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
    parts = _NAME_PART.findall(_ROOT_PREFIX.sub("", name, count=1))
    return ".".join(
        part[1:-1] if part.startswith("«") and _BARE_COMPONENT.fullmatch(part[1:-1]) else part
        for part in parts
    )


def _check_axiom_reports(stdout: bytes, declaration: str, report_line: int) -> LeanCheckResult:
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
    """Verify a named declaration in a trusted local Lean file via ``lean --stdin --json``."""

    def __init__(
        self, *, runner: Callable[..., ProcessResult] = run_argv, executable: str = "lean"
    ) -> None:
        self._runner = runner
        self._executable = executable

    def verify(
        self, source_path: Path | str, declaration: str, *, timeout: float = 30.0
    ) -> LeanCheckResult:
        """Check a fully qualified name with one appended, scoped ``#print axioms``."""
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
                max_output_bytes=_CHECKER_OUTPUT_LIMIT,
                cwd=path.parent,
                input_bytes=payload,
            )
        except OSError:
            return LeanCheckResult(False, reason="lean_spawn_failed")
        if result.timed_out:
            return LeanCheckResult(False, reason="lean_timeout")
        if result.returncode != 0:
            return LeanCheckResult(False, reason="lean_failed")
        if result.stderr or len(result.stdout) >= _CHECKER_OUTPUT_LIMIT or (
            result.stdout and not result.stdout.endswith(b"\n")
        ):
            return LeanCheckResult(False, reason="incomplete_output")
        return _check_axiom_reports(result.stdout, _canonical_name(declaration), payload.count(b"\n"))


def lean_code_mask(code: str) -> str:
    """Blank comments, string/char literals and «quoted» identifiers to spaces, keeping newlines."""
    src = code or ""
    out = list(src)
    n = len(src)
    i = 0

    def blank(a: int, b: int) -> None:
        for k in range(a, min(b, n)):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        ch = src[i]
        prev = src[i - 1] if i > 0 else ""
        if src.startswith("--", i):
            j = src.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
            continue
        if src.startswith("/-", i):
            depth = 0
            j = i
            while j < n:
                if src.startswith("/-", j):
                    depth += 1
                    j += 2
                    continue
                if src.startswith("-/", j):
                    depth -= 1
                    j += 2
                    if depth == 0:
                        break
                    continue
                j += 1
            blank(i, j)
            i = j
            continue
        if ch == "r" and not (prev and _IDENT_CHARS.match(prev)):
            raw = re.match(r'r(#*)"', src[i:])
            if raw:
                close = '"' + raw.group(1)
                j = src.find(close, i + len(raw.group(0)))
                j = n if j < 0 else j + len(close)
                blank(i, j)
                i = j
                continue
        if ch == '"':
            j = i + 1
            while j < n and src[j] != '"':
                j += 2 if src[j] == "\\" else 1
            j = min(n, j + 1)
            blank(i, j)
            i = j
            continue
        if ch == "'" and not (prev and _IDENT_CHARS.match(prev)):
            char = re.match(r"'(?:\\(?:x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|.)|[^\\'\n])'", src[i:])
            if char:
                blank(i, i + len(char.group(0)))
                i += len(char.group(0))
                continue
        if ch == "«":
            j = src.find("»", i + 1)
            j = n if j < 0 else j + 1
            blank(i, j)
            i = j
            continue
        i += 1
    return "".join(out)


def split_import_header(code: str) -> tuple[str, str]:
    """Split a snippet into its leading blank/comment/``import`` lines and the remaining body."""
    lines = code.splitlines(keepends=True)
    masked = lean_code_mask(code).splitlines(keepends=True)
    cut = 0
    for index, line in enumerate(masked):
        text = line.strip()
        if not text:
            continue
        if re.match(r"import\s", text + " "):
            cut = index + 1
            continue
        break
    return "".join(lines[:cut]), "".join(lines[cut:])


def _is_dataless(path: str) -> bool:
    try:
        return bool(os.stat(path).st_flags & _SF_DATALESS)
    except (OSError, AttributeError):
        return False


def _path_sig(path: str) -> tuple[int, int] | None:
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size


def discover_lean_paths(roots: Sequence[Path | str]) -> list[str]:
    """Collect ``.lake`` build library directories of the configured Lean projects (Mathlib caches)."""
    out: list[str] = []
    seen: set[str] = set()
    for root in roots:
        base = os.fspath(root)
        packages = os.path.join(base, ".lake", "packages")
        if os.path.isdir(packages):
            for lib in sorted(glob.glob(os.path.join(packages, "*", ".lake", "build", "lib", "lean"))):
                if lib not in seen and os.path.isdir(lib):
                    seen.add(lib)
                    out.append(lib)
        own = os.path.join(base, ".lake", "build", "lib", "lean")
        if own not in seen and os.path.isdir(own):
            seen.add(own)
            out.append(own)
    return out


def find_lean_executable(
    configured: str,
    *,
    elan_home: Path | None = None,
    sandbox: Path | str | None = None,
) -> str | None:
    """Resolve the Lean binary: explicit path, sandbox ``lean-toolchain`` pin, numeric-newest elan toolchain, or PATH."""
    from .toolchains import TOOLCHAIN_PREFIX, lean_tag_key, pinned_lean_tag

    if os.path.isabs(configured):
        return configured if os.access(configured, os.X_OK) else None
    home = elan_home if elan_home is not None else Path(os.environ.get("ELAN_HOME", "~/.elan")).expanduser()
    if sandbox is not None and (tag := pinned_lean_tag(sandbox)):
        pinned = home / "toolchains" / f"{TOOLCHAIN_PREFIX}{tag}" / "bin" / "lean"
        if os.access(pinned, os.X_OK):
            return str(pinned)
    candidates = glob.glob(os.path.join(home, "toolchains", "*", "bin", "lean"))

    def _sort_key(path: str) -> tuple[tuple[int, int, int, int, str], str]:
        tc_name = Path(path).parent.parent.name
        tag = tc_name[len(TOOLCHAIN_PREFIX):] if tc_name.startswith(TOOLCHAIN_PREFIX) else tc_name
        return lean_tag_key(tag), tc_name

    for candidate in sorted(candidates, key=_sort_key, reverse=True):
        if os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which(configured)
    return found if found and os.access(found, os.X_OK) else None


def _result(status: str, *, error: str = "", sorry: int = 0, axioms: Sequence[str] = (), elapsed_ms: int = 0,
            **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "status": status,
        "verified": False,
        "diagnostics": "",
        "sorry_count": sorry,
        "custom_axioms": list(axioms),
        "elapsed_ms": elapsed_ms,
    }
    if error:
        out["error"] = error
    out.update(extra)
    return out


def diagnostics_for(uri: str, frame: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Extract normalized per-URI diagnostic records from a ``textDocument/publishDiagnostics`` frame."""
    if frame.get("method") != "textDocument/publishDiagnostics":
        return None
    params = frame.get("params")
    if not isinstance(params, dict) or params.get("uri") != uri or not isinstance(params.get("diagnostics"), list):
        return None
    return [
        {"severity": d.get("severity"), "line": (d.get("range") or {}).get("start", {}).get("line"),
         "character": (d.get("range") or {}).get("start", {}).get("character"), "message": str(d.get("message") or "")}
        for d in params["diagnostics"] if isinstance(d, dict)
    ]


def goal_failure(
    status: str, reason: str, diagnostics: list[dict[str, Any]], location: tuple[int, int], elapsed_ms: int,
) -> dict[str, Any]:
    """Build the standardized failure payload for ``LeanLspClient.inspect_goal``."""
    return {"ok": False, "status": status, "error": reason, "goals": [], "rendered": "", "term_goal": "",
            "diagnostics": diagnostics, "line": location[0], "character": location[1], "elapsed_ms": elapsed_ms}


class LeanLspClient:
    """On-demand ``lean --server`` JSON-RPC client for interactive tactic goal inspection."""

    def __init__(self, *, idle_timeout_s: float = _LSP_IDLE_TIMEOUT_S) -> None:
        self._idle_timeout_s = max(0.05, float(idle_timeout_s))
        self._resident = ResidentProcess(idle_seconds=self._idle_timeout_s, stderr_limit=4096, grace=1.5)

    def close(self) -> None:
        """Terminate any live ``lean --server`` process group cleanly."""
        self._resident.close()

    def status(self) -> dict[str, Any]:
        """Observe the resident ``lean --server`` child without spawning or altering its idle timer."""
        return self._resident.status()

    @staticmethod
    def _send_frame(child: ResidentChild, payload: dict[str, Any], deadline: float) -> None:
        proc = child.process
        if proc.stdin is None:
            raise OSError("Lean LSP server is not running.")
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        frame = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
        fd = proc.stdin.fileno()
        os.set_blocking(fd, False)
        view = memoryview(frame)
        offset = 0
        with selectors.DefaultSelector() as sel:
            sel.register(fd, selectors.EVENT_WRITE)
            while offset < len(view):
                child.check_canceled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Lean LSP server timed out.")
                if not sel.select(timeout=min(0.1, remaining)):
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Lean LSP server timed out.")
                    continue
                try:
                    written = os.write(fd, view[offset:offset + 65536])
                except BlockingIOError:
                    continue
                if written == 0:
                    raise OSError("Lean LSP stdin closed unexpectedly.")
                offset += written

    @staticmethod
    def _read_frame(child: ResidentChild, deadline: float) -> dict[str, Any] | None:
        proc = child.process
        if proc.stdout is None:
            return None
        buf: bytearray = child.state.setdefault("buf", bytearray())
        fd = proc.stdout.fileno()
        os.set_blocking(fd, False)
        with selectors.DefaultSelector() as sel:
            sel.register(fd, selectors.EVENT_READ)
            while True:
                child.check_canceled()
                sep = buf.find(b"\r\n\r\n")
                if sep >= 0:
                    if sep > MAX_LSP_HEADER_BYTES:
                        raise ValueError(f"Lean LSP header exceeded {MAX_LSP_HEADER_BYTES} bytes.")
                    header = buf[:sep].decode("ascii", errors="replace")
                    content_length = LeanLspClient._parse_content_length(header)
                    total = sep + 4 + content_length
                    if len(buf) >= total:
                        raw = bytes(buf[sep + 4:total])
                        del buf[:total]
                        obj = json.loads(raw.decode("utf-8"))
                        return obj if isinstance(obj, dict) else None
                elif len(buf) > MAX_LSP_HEADER_BYTES:
                    raise ValueError(f"Lean LSP header exceeded {MAX_LSP_HEADER_BYTES} bytes without terminator.")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Lean LSP server timed out.")
                if not sel.select(timeout=min(0.1, remaining)):
                    if not _leader_is_running(proc):
                        return None
                    continue
                try:
                    chunk = os.read(fd, 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    return None
                buf.extend(chunk)

    @classmethod
    def _ensure_initialized(cls, child: ResidentChild, cwd: Path, deadline: float) -> None:
        if child.state.get("initialized"):
            return
        init_id = int(child.state.get("next_id", 1))
        child.state["next_id"] = init_id + 1
        cls._send_frame(
            child,
            {
                "jsonrpc": "2.0",
                "id": init_id,
                "method": "initialize",
                "params": {"processId": os.getpid(), "rootUri": cwd.resolve().as_uri(), "capabilities": {}},
            },
            deadline,
        )
        while True:
            msg = cls._read_frame(child, deadline)
            if msg is None:
                raise OSError("Lean LSP server exited during initialize.")
            if msg.get("id") == init_id:
                if "error" in msg:
                    raise OSError(f"Lean LSP initialize error: {msg['error']}")
                break
        cls._send_frame(child, {"jsonrpc": "2.0", "method": "initialized", "params": {}}, deadline)
        child.state["initialized"] = True

    @staticmethod
    def _parse_content_length(header: str) -> int:
        content_length = -1
        for line in header.split("\r\n"):
            if line.lower().startswith("content-length:"):
                try:
                    content_length = int(line.split(":", 1)[1].strip())
                except ValueError:
                    content_length = -1
        if content_length < 0 or content_length > _LSP_MAX_FRAME_BYTES:
            raise ValueError(f"Invalid Lean LSP Content-Length: {content_length}")
        return content_length

    def inspect_goal(
        self,
        *,
        binary: str,
        cwd: Path,
        env: dict[str, str],
        code: str,
        line: int,
        character: int,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Inspect tactic goals, term goal, and diagnostics at a 0-based ``(line, character)`` position."""
        if type(line) is not int or line < 0 or type(character) is not int or character < 0:
            return {"ok": False, "status": "failed", "error": "line and character must be non-negative integers."}
        started = time.monotonic()
        job = current_job.get()
        budget = job.budget(timeout_s) if job is not None else timeout_s
        deadline = started + (float("inf") if budget is None else budget)
        cwd.mkdir(parents=True, exist_ok=True)
        os.chmod(cwd, stat.S_IRWXU)
        uri = (cwd.resolve() / f"_goal_{secrets.token_hex(8)}.lean").as_uri()
        diagnostics: list[dict[str, Any]] = []
        key = (binary, os.fspath(cwd), env.get("LEAN_PATH", ""))

        def exchange(child: ResidentChild, exchange_deadline: float) -> tuple[int, int, dict[int, dict[str, Any]]]:
            nonlocal diagnostics
            self._ensure_initialized(child, cwd, exchange_deadline)
            self._resident.update_metadata(initialized=True, progress={"stage": "elaborating"})
            if job is not None:
                job.on_phase("lsp_elaborating")
            self._send_frame(child, {
                "jsonrpc": "2.0", "method": "textDocument/didOpen",
                "params": {"textDocument": {"uri": uri, "languageId": "lean4", "version": 1, "text": code}},
            }, exchange_deadline)
            while True:
                msg = self._read_frame(child, exchange_deadline)
                if msg is None:
                    raise OSError("Lean LSP server exited while elaborating snippet.")
                if (updated := diagnostics_for(uri, msg)) is not None:
                    diagnostics = updated
                elif msg.get("method") == "$/lean/fileProgress":
                    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                    td = params.get("textDocument") if isinstance(params.get("textDocument"), dict) else {}
                    if td.get("uri") == uri:
                        processing = params.get("processing") or []
                        self._resident.update_metadata(progress={"stage": "elaborating", "processing": len(processing)})
                        if job is not None:
                            job.on_state()
                        if not processing:
                            break

            if job is not None:
                job.on_phase("lsp_query")
            goal_id = int(child.state.get("next_id", 1))
            term_id = goal_id + 1
            child.state["next_id"] = goal_id + 2
            req_params = {"textDocument": {"uri": uri}, "position": {"line": line, "character": character}}
            self._send_frame(child, {"jsonrpc": "2.0", "id": goal_id, "method": "$/lean/plainGoal", "params": req_params}, exchange_deadline)
            self._send_frame(child, {"jsonrpc": "2.0", "id": term_id, "method": "$/lean/plainTermGoal", "params": req_params}, exchange_deadline)
            responses: dict[int, dict[str, Any]] = {}
            while len(responses) < 2:
                msg = self._read_frame(child, exchange_deadline)
                if msg is None:
                    raise OSError("Lean LSP server exited before replying to goal query.")
                if (msg_id := msg.get("id")) in (goal_id, term_id):
                    responses[int(msg_id)] = msg
                elif (updated := diagnostics_for(uri, msg)) is not None:
                    diagnostics = updated
            try:
                self._send_frame(child, {"jsonrpc": "2.0", "method": "textDocument/didClose",
                                         "params": {"textDocument": {"uri": uri}}}, exchange_deadline)
            except OSError:
                pass
            return goal_id, term_id, responses

        child_ref = []

        def tracked(child: ResidentChild, cutoff: float):
            child_ref.append(child)
            return exchange(child, cutoff)

        try:
            goal_id, term_id, responses = self._resident.use(
                key, [binary, "--server"], env, deadline, tracked,
                **(dict(cancel_event=job.cancel_event, on_output=job.on_output, job_id=job.job_id,
                        phase="lsp_goal", on_state=job.on_state) if job is not None else {}),
            )
        except TimeoutError:
            return goal_failure("timeout", f"Lean LSP exceeded the {budget:g}s limit." if budget is not None else "Lean LSP timed out.",
                                diagnostics, (line, character), int((time.monotonic() - started) * 1000))
        except (OSError, ValueError) as exc:
            error = str(exc)
            if child_ref:
                child = child_ref[0]
                if child.process.returncode is not None:
                    error += f" (exit code {child.process.returncode})"
                error = f"{error}\n{child.stderr_tail.decode(errors='replace')}".strip()
            return goal_failure("failed", error, diagnostics, (line, character), int((time.monotonic() - started) * 1000))

        goal_res = responses.get(goal_id, {}).get("result")
        term_res = responses.get(term_id, {}).get("result")
        goals = list(goal_res.get("goals") or []) if isinstance(goal_res, dict) else []
        rendered = str(goal_res.get("rendered") or "") if isinstance(goal_res, dict) else ""
        term_goal = str(term_res.get("goal") or "") if isinstance(term_res, dict) else ""
        return {
            "ok": True,
            "status": "ok",
            "goals": [str(g) for g in goals],
            "rendered": rendered,
            "term_goal": term_goal,
            "diagnostics": diagnostics,
            "line": line,
            "character": character,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }


@dataclass
class _StatusCache:
    value: dict[str, Any] | None = None
    at: float = 0.0
    fingerprint: tuple[Any, ...] | None = None


class LeanSnippetVerifier:
    """Verify Lean 4 snippets and inspect interactive tactic goals in a private sandbox."""

    def __init__(
        self,
        sandbox_dir: Path | str,
        *,
        executable: str = "lean",
        project_roots: Sequence[Path | str] = (),
        runner: Callable[..., ProcessResult] = run_argv,
        elan_home: Path | None = None,
        lsp_client: LeanLspClient | None = None,
    ) -> None:
        self._sandbox = Path(sandbox_dir)
        self._executable = executable
        self._roots = [Path(p) for p in project_roots]
        self._runner = runner
        self._elan_home = elan_home
        self._lsp = lsp_client if lsp_client is not None else LeanLspClient()
        self._lock = threading.Lock()
        self._cache = _StatusCache()
        self._warming = False
        self._activity = ProcessActivity()

    def close(self) -> None:
        """Release any active Lean LSP server process."""
        self._lsp.close()

    def _all_roots(self) -> list[str]:
        return [os.fspath(p) for p in self._roots] + [os.fspath(self._sandbox)]

    def _fingerprint(self, binary: str | None) -> tuple[Any, ...]:
        sigs: list[Any] = [binary or "", _path_sig(binary) if binary else None]
        for root in self._all_roots():
            for sub in ("", ".lake", ".lake/packages", ".lake/build/lib/lean"):
                sigs.append(_path_sig(os.path.join(root, sub) if sub else root))
        if self._cache.value:
            for lib in self._cache.value.get("lean_paths") or ():
                sigs.append((lib, _path_sig(lib), _path_sig(os.path.join(lib, "Mathlib.olean"))))
        return tuple(sigs)

    def _fast_status(self, binary: str | None, *, version: str = "") -> dict[str, Any]:
        paths = discover_lean_paths(self._all_roots())
        has_mathlib = any(
            os.path.isfile(os.path.join(p, "Mathlib.olean")) and not _is_dataless(os.path.join(p, "Mathlib.olean"))
            for p in paths
        )
        return {
            "available": bool(binary),
            "binary": binary or "",
            "version": version,
            "sandbox_dir": os.fspath(self._sandbox),
            "has_mathlib": has_mathlib,
            "lean_paths": paths,
        }

    def _probe_and_store(self, binary: str | None) -> dict[str, Any]:
        version = ""
        if binary:
            try:
                probe = self._runner([binary, "--version"], timeout=4.0, max_output_bytes=65536)
            except OSError:
                probe = None
            if probe is not None and probe.returncode == 0 and not probe.timed_out:
                lines = probe.stdout.decode("utf-8", "replace").strip().splitlines()
                version = lines[0] if lines else ""
        value = self._fast_status(binary, version=version)
        with self._lock:
            self._cache = _StatusCache(value, time.monotonic(), None)
            self._cache.fingerprint = self._fingerprint(binary)
        return {**value, "lean_paths": list(value["lean_paths"])}

    def runtime_status(self) -> dict[str, Any]:
        """Expose the current Lean compiler or resident LSP runtime without discovery."""
        compile_state = self._activity.status()
        return compile_state if compile_state["running"] else self._lsp_runtime()

    def _lsp_runtime(self) -> dict[str, Any]:
        state = self._lsp.status()
        state["stderr_tail"] = state["stderr_tail"].decode(errors="replace")
        return state

    def status(self, *, force: bool = False, non_blocking: bool = False, probe: bool | None = None) -> dict[str, Any]:
        """Report toolchain availability and live Lean compiler and LSP state."""
        return {**self._toolchain_status(force=force, non_blocking=non_blocking, probe=probe),
                "lsp": self._lsp_runtime(), "runtime": self.runtime_status()}

    def _toolchain_status(self, *, force: bool, non_blocking: bool, probe: bool | None) -> dict[str, Any]:
        """Return toolchain availability, version, Mathlib presence and library paths.

        When ``probe=False`` (passive metadata mode), returns fresh cached status or filesystem-only
        metadata without spawning ``lean --version`` or starting a background warm thread.
        """
        should_probe = True if probe is None else bool(probe)
        binary = find_lean_executable(self._executable, elan_home=self._elan_home, sandbox=self._sandbox)
        with self._lock:
            fingerprint = self._fingerprint(binary)
            now = time.monotonic()
            cached = self._cache
            if (
                not force and cached.value is not None and now - cached.at < _STATUS_TTL_S
                and cached.fingerprint == fingerprint
            ):
                return {**cached.value, "lean_paths": list(cached.value["lean_paths"])}
            if not should_probe and not force:
                stale = (
                    {**cached.value, "lean_paths": list(cached.value["lean_paths"])}
                    if cached.value is not None and cached.value.get("binary") == (binary or "")
                    else None
                )
                return stale if stale is not None else self._fast_status(binary)
            if non_blocking:
                stale = (
                    {**cached.value, "lean_paths": list(cached.value["lean_paths"])}
                    if cached.value is not None and cached.value.get("binary") == (binary or "")
                    else None
                )
                start_bg = not self._warming
                if start_bg:
                    self._warming = True
            else:
                stale = None
                start_bg = False
        if non_blocking:
            if start_bg:
                def _warm() -> None:
                    try:
                        self._probe_and_store(binary)
                    finally:
                        with self._lock:
                            self._warming = False

                threading.Thread(target=_warm, name="lean-status-warm", daemon=True).start()
            return stale if stale is not None else self._fast_status(binary)
        return self._probe_and_store(binary)

    @staticmethod
    def _lean_env(binary: str, status: dict[str, Any]) -> dict[str, str]:
        env = dict(os.environ)
        toolchain_lib = os.path.join(os.path.dirname(os.path.dirname(binary)), "lib", "lean")
        paths = list(status["lean_paths"]) + ([toolchain_lib] if os.path.isdir(toolchain_lib) else [])
        if paths:
            env["LEAN_PATH"] = os.pathsep.join(paths)
        else:
            env.pop("LEAN_PATH", None)
        return env

    def _run(self, binary: str, source: str, env: dict[str, str], timeout_s: float | None) -> ProcessResult:
        self._sandbox.mkdir(parents=True, exist_ok=True)
        os.chmod(self._sandbox, stat.S_IRWXU)
        return self._activity.run(
            self._runner, [binary, "--stdin"],
            independent=True,
            timeout=timeout_s,
            max_output_bytes=_SNIPPET_OUTPUT_LIMIT,
            cwd=self._sandbox,
            env=env,
            input_bytes=source.encode("utf-8"),
        )

    def check_axioms(self, code: str, binary: str, env: dict[str, str], timeout_s: float | None) -> dict[str, Any]:
        """Run 2: report the axioms of every constant the snippet adds; ``ok`` is False when incomplete."""
        nonce = "AXCHK" + secrets.token_hex(12)
        header, body = split_import_header(code)
        source = (
            "import Lean\n" + header + ("\n" if header and not header.endswith("\n") else "")
            + _AXIOM_PRELUDE + "\n" + body + "\n" + _AXIOM_CHECKER.replace("@NONCE@", nonce)
        )
        try:
            proc = self._run(binary, source, env, timeout_s)
        except OSError as exc:
            return {"ok": False, "reason": f"axiom_check_spawn_failed: {exc}", "decls": {}, "examples": 0}
        if proc.timed_out:
            return {"ok": False, "reason": "axiom_check_timeout", "decls": {}, "examples": 0}
        decls: dict[str, list[str]] = {}
        done: int | None = None
        for line in proc.stdout.decode("utf-8", "replace").splitlines():
            parts = line.rstrip("\r").split("\t")
            if nonce not in parts:
                continue
            parts = parts[parts.index(nonce):]
            if len(parts) >= 3 and parts[1] == "AX":
                decls[parts[2]] = [a for a in parts[3:] if a]
            elif len(parts) >= 3 and parts[1] == "DONE":
                try:
                    done = int(parts[2])
                except ValueError:
                    done = None
        if proc.returncode != 0:
            return {"ok": False, "reason": f"axiom_check_rc_{proc.returncode}", "decls": decls, "examples": 0}
        if done is None or done != len(decls):
            return {"ok": False, "reason": "axiom_check_incomplete", "decls": decls, "examples": 0}
        examples = sum(1 for n in decls if n == _EXAMPLE_DEF_NAME or n.startswith(_EXAMPLE_DEF_NAME + "._@"))
        return {"ok": True, "reason": "", "decls": decls, "examples": examples}

    def verify(self, code: str, *, timeout_s: float | None = None) -> dict[str, Any]:
        """Compile a snippet and classify it as verified, partial_sorry, custom_axioms, unchecked or failed."""
        if not isinstance(code, str) or not code.strip():
            return _result("failed", error="Empty Lean snippet.")
        masked = lean_code_mask(code)
        sorry_hits = len(_SORRY_WORD_RE.findall(masked))
        axiom_hints = _AXIOM_HINT_RE.findall(masked)
        example_count = len(_EXAMPLE_RE.findall(masked))
        status = self.status()
        binary = status["binary"]
        if not binary:
            return _result("unavailable", error="No Lean 4 executable was found.", sorry=sorry_hits, axioms=axiom_hints)
        if _MATHLIB_IMPORT_RE.search(masked) and not status["has_mathlib"]:
            return _result(
                "unavailable",
                error="The snippet imports Mathlib, which is not installed in the Lean sandbox; it was not compiled.",
                sorry=sorry_hits, axioms=axiom_hints, needs_mathlib=True,
            )
        env = self._lean_env(binary, status)
        budget = timeout_s
        job = current_job.get()
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        if job is not None:
            job.on_phase("pass1_compile")
        try:
            proc = self._run(binary, code, env, budget)
        except OSError as exc:
            return _result("unavailable", error=f"Failed to start Lean: {exc}", sorry=sorry_hits,
                           axioms=axiom_hints, elapsed_ms=elapsed())
        if proc.canceled:
            return _result("canceled", error="Lean execution canceled.", elapsed_ms=elapsed())
        if proc.timed_out:
            return _result("timeout", error=f"Lean exceeded the {budget:g}s limit." if budget is not None else "Lean timed out.", sorry=sorry_hits,
                           axioms=axiom_hints, elapsed_ms=elapsed())
        diagnostics = "\n".join(
            x for x in (proc.stdout.decode("utf-8", "replace").strip(), proc.stderr.decode("utf-8", "replace").strip())
            if x
        ).strip()
        warn_sorry = bool(_WARNING_SORRY_RE.search(diagnostics))
        out: dict[str, Any] = {
            "returncode": proc.returncode,
            "diagnostics": diagnostics[:_DIAGNOSTICS_LIMIT],
            "version": status["version"],
        }
        if proc.returncode != 0:
            out.update({
                "status": "failed", "verified": False,
                "sorry_count": sorry_hits + (1 if warn_sorry and sorry_hits == 0 else 0),
                "custom_axioms": axiom_hints, "axiom_check": "skipped", "elapsed_ms": elapsed(),
            })
            return out
        if job is not None:
            job.on_phase("pass2_axiom_audit")
        check = self.check_axioms(code, binary, env, budget)
        all_axioms = sorted({a for axs in check["decls"].values() for a in axs})
        nonstandard = [a for a in all_axioms if a not in STANDARD_AXIOMS]
        user_decls = [n for n in check["decls"] if not n.startswith("_aux_")]
        uses_sorry = "sorryAx" in nonstandard
        custom = [a for a in nonstandard if a != "sorryAx"]
        out.update({
            "axioms": all_axioms,
            "nonstandard_axioms": nonstandard,
            "checked_declarations": len(user_decls),
            "elapsed_ms": elapsed(),
            "sorry_count": max(sorry_hits, 1) if uses_sorry or warn_sorry else sorry_hits,
            "custom_axioms": custom,
        })
        axiom_check = "ok" if check["ok"] else check["reason"]
        if uses_sorry or warn_sorry:
            out.update({"status": "partial_sorry", "verified": False, "axiom_check": axiom_check})
            return out
        if custom:
            out.update({"status": "custom_axioms", "verified": False, "axiom_check": axiom_check})
            return out
        problem = ""
        if not check["ok"]:
            problem = f"The axiom query returned an incomplete result ({check['reason']}); standard axioms are unconfirmed."
        elif check["examples"] != example_count:
            problem = (
                f"Example count mismatch (source {example_count}, traced {check['examples']}); "
                "the axioms of every example are unconfirmed."
            )
        elif not user_decls:
            problem = "The snippet has no traceable declaration (theorem, def or example)."
        if problem:
            out.update({"status": "unchecked", "verified": False, "error": problem,
                        "axiom_check": check["reason"] or "mismatch"})
            return out
        out.update({"status": "verified", "verified": True, "axiom_check": "ok"})
        return out

    def inspect_goal(
        self,
        code: str,
        line: int,
        character: int,
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Query the interactive Lean 4 LSP goal state and diagnostics at 0-based ``(line, character)``."""
        if not isinstance(code, str) or not code.strip():
            return {"ok": False, "status": "failed", "error": "Empty Lean snippet.", "goals": [], "diagnostics": []}
        masked = lean_code_mask(code)
        status = self.status()
        binary = status["binary"]
        if not binary:
            return {"ok": False, "status": "unavailable", "error": "No Lean 4 executable was found.", "goals": [], "diagnostics": []}
        if _MATHLIB_IMPORT_RE.search(masked) and not status["has_mathlib"]:
            return {
                "ok": False,
                "status": "unavailable",
                "error": "The snippet imports Mathlib, which is not installed in the Lean sandbox.",
                "needs_mathlib": True,
                "goals": [],
                "diagnostics": [],
            }
        env = self._lean_env(binary, status)
        res = self._lsp.inspect_goal(
            binary=binary,
            cwd=self._sandbox,
            env=env,
            code=code,
            line=line,
            character=character,
            timeout_s=timeout_s,
        )
        res["version"] = status["version"]
        return res
