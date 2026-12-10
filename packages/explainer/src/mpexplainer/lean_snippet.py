"""Two-run Lean 4 verification of a standalone code snippet.

Run 1 compiles the snippet as written; its exit code and diagnostics are authoritative.
Run 2 (only after a clean run 1) prepends ``import Lean``, rewrites every ``example`` into
a hygienically named ``def`` and appends a metaprogram that prints, behind a per-run random
nonce, the axioms every new constant depends on. A snippet is ``verified`` only when run 1
succeeds, run 2 returns a complete report for at least one declaration and all reported
axioms are standard. Regular expressions only provide hints and never decide success.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import glob
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import threading
import time
from typing import Any

from mpcore.process import ProcessResult, run_argv

STANDARD_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
_SF_DATALESS = 0x40000000
_SORRY_WORD_RE = re.compile(r"\b(sorry|admit)\b")
_AXIOM_HINT_RE = re.compile(
    r"(?m)^\s*(?:@\[[^\]]*\]\s*)?(?:(?:private|protected|noncomputable|unsafe|partial)\s+)*axiom\s+([A-Za-z_][\w'.]*)"
)
_EXAMPLE_RE = re.compile(r"(?<![\w'.])example(?![\w'!?])")
_WARNING_SORRY_RE = re.compile(r"uses ['`]?sorry['`]?", re.I)
_MATHLIB_IMPORT_RE = re.compile(r"(?m)^\s*import\s+Mathlib\b")
_IDENT_CHARS = re.compile(r"[\w'!?Ͱ-Ͽἀ-῿₀-ₜᵢ-ᵪ]")
_EXAMPLE_DEF_NAME = "__axchk_example"
_OUTPUT_LIMIT = 4 * 1024 * 1024
_DIAGNOSTICS_LIMIT = 16000
_STATUS_TTL_S = 120.0
_MAX_BUDGET_S = 180.0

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


def find_lean_executable(configured: str, *, elan_home: Path | None = None) -> str | None:
    """Resolve the Lean binary: an executable configured path, then elan toolchains, then PATH."""
    if os.path.isabs(configured):
        return configured if os.access(configured, os.X_OK) else None
    home = elan_home if elan_home is not None else Path(os.environ.get("ELAN_HOME", "~/.elan")).expanduser()
    for candidate in sorted(glob.glob(os.path.join(home, "toolchains", "*", "bin", "lean")), reverse=True):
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


@dataclass
class _StatusCache:
    value: dict[str, Any] | None = None
    at: float = 0.0
    fingerprint: tuple[Any, ...] | None = None


class LeanSnippetVerifier:
    """Verify Lean 4 snippets in a private sandbox directory with a discovered toolchain."""

    def __init__(
        self,
        sandbox_dir: Path | str,
        *,
        executable: str = "lean",
        project_roots: Sequence[Path | str] = (),
        runner: Callable[..., ProcessResult] = run_argv,
        elan_home: Path | None = None,
    ) -> None:
        self._sandbox = Path(sandbox_dir)
        self._executable = executable
        self._roots = [Path(p) for p in project_roots]
        self._runner = runner
        self._elan_home = elan_home
        self._lock = threading.Lock()
        self._cache = _StatusCache()
        self._warming = False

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

    def status(self, *, force: bool = False, non_blocking: bool = False) -> dict[str, Any]:
        """Return toolchain availability, version, Mathlib presence and library paths (cached)."""
        binary = find_lean_executable(self._executable, elan_home=self._elan_home)
        with self._lock:
            fingerprint = self._fingerprint(binary)
            now = time.monotonic()
            cached = self._cache
            if (
                not force and cached.value is not None and now - cached.at < _STATUS_TTL_S
                and cached.fingerprint == fingerprint
            ):
                return {**cached.value, "lean_paths": list(cached.value["lean_paths"])}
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
        return env

    def _run(self, binary: str, source: str, env: dict[str, str], timeout_s: float) -> ProcessResult:
        self._sandbox.mkdir(parents=True, exist_ok=True)
        os.chmod(self._sandbox, stat.S_IRWXU)
        return self._runner(
            [binary, "--stdin"],
            timeout=timeout_s,
            max_output_bytes=_OUTPUT_LIMIT,
            cwd=self._sandbox,
            env=env,
            input_bytes=source.encode("utf-8"),
        )

    def check_axioms(self, code: str, binary: str, env: dict[str, str], timeout_s: float) -> dict[str, Any]:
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

    def verify(self, code: str, *, timeout_s: float = 150.0) -> dict[str, Any]:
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
        budget = max(2.0, min(float(timeout_s), _MAX_BUDGET_S))
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        try:
            proc = self._run(binary, code, env, budget)
        except OSError as exc:
            return _result("unavailable", error=f"Failed to start Lean: {exc}", sorry=sorry_hits,
                           axioms=axiom_hints, elapsed_ms=elapsed())
        if proc.timed_out:
            return _result("timeout", error=f"Lean exceeded the {budget:.0f}s limit.", sorry=sorry_hits,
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
        check = self.check_axioms(code, binary, env, max(10.0, budget - (time.monotonic() - started)))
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
