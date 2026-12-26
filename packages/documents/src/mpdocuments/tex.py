"""Compile a .tex document in the cache and return TeX-computed numbering, citations, TOC, and bibliography.

latexmk builds into a per-document cache directory (the source tree is never written) with shell escape
off and ``openout_any=p``. The .aux/.bbl results replace label keys at display time; when compilation
fails, a user-built .aux next to the source is used only if it is newer than every source file.
``\\cref``/``\\autoref`` calls reported by the browser are typeset on an appended probe page and read
back with pdftotext, so the reader sees exactly what TeX prints.
"""

from __future__ import annotations

import collections
from collections.abc import Callable, Sequence
import hashlib
import os
from pathlib import Path
import re
import shutil
import threading
import time
import unicodedata
from tempfile import TemporaryDirectory
from typing import Any

from mpcore.cache import EvictionEntry, select_evictions_under_budget
from mpcore.fs import resolve_within_root, write_file_locked
from mpcore.process import run_argv

from ._artifacts import _Runner
from .conversion import NO_NETWORK_PROFILE, SANDBOX_EXEC

TEXBIN = "/Library/TeX/texbin"
TIMEOUT_S = 180.0
BBL_MAX = 1024 * 1024
CALLS_MAX = 3000
PRETEX_MAX = 150_000
PDFTOTEXT_DIRS = ("/opt/homebrew/bin", "/usr/local/bin")
TEXBUILD_CACHE_KEEP = 512 * 1024 * 1024
TEXBUILD_BUSY_S = 600.0
CALL_RE = re.compile(r"^(cref|Cref|crefrange|Crefrange|autoref):"
                     r"([A-Za-z0-9:_.\-+/@]+(?:,[A-Za-z0-9:_.\-+/@]+)*)$")
_PROBE_RE = re.compile(r"TPRB(\d+) (.*?) ?TPRE\1(?!\d)")
_ACCENT = {"'": "\u0301", "`": "\u0300", "^": "\u0302", '"': "\u0308", "~": "\u0303",
           "=": "\u0304", ".": "\u0307", "u": "\u0306", "v": "\u030C", "H": "\u030B",
           "c": "\u0327", "k": "\u0328", "r": "\u030A"}
_LOCKS: collections.defaultdict[str, threading.Lock] = collections.defaultdict(threading.Lock)
_LOCKS_GUARD = threading.Lock()


def pretex_for(calls: Sequence[str] | None) -> tuple[str, list[str]]:
    """Valid reference calls -> (pretex appending one probe line per call, calls used); keys are whitelisted."""
    used: list[str] = []
    seen: set[str] = set()
    parts: list[str] = []
    size = 0
    for call in calls or []:
        match = CALL_RE.match(call) if isinstance(call, str) and len(call) < 400 else None
        if not match or call in seen:
            continue
        macro, keys = match.group(1), match.group(2).split(",")
        if macro.endswith("range"):
            if len(keys) != 2:
                continue
            body = "\\%s{%s}{%s}" % (macro, keys[0], keys[1])
        elif macro == "autoref":
            if len(keys) != 1:
                continue
            body = "\\autoref{%s}" % keys[0]
        else:
            body = "\\%s{%s}" % (macro, ",".join(keys))
        index = len(used)
        # An undefined macro (package not loaded) leaves the probe empty instead of breaking the build.
        line = "\\par TPRB%d \\ifdefined\\%s%s\\fi{} TPRE%d" % (index, macro, body, index)
        if size + len(line) > PRETEX_MAX or len(used) >= CALLS_MAX:
            break
        seen.add(call)
        used.append(call)
        parts.append(line)
        size += len(line)
    if not used:
        return "", []
    # Line-number packages would insert numbers into the probe lines; switch them off for the probe page.
    return ("\\AtEndDocument{\\clearpage\\begingroup\\ifdefined\\nolinenumbers\\nolinenumbers\\fi"
            "\\parindent0pt\\raggedright" + "".join(parts) + "\\par\\endgroup}"), used


def _parse_probe_text(text: str, used: Sequence[str]) -> dict[str, str]:
    """Map probe markers in pdftotext output back to their calls; undefined references (??) are dropped."""
    flat = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text))
    out: dict[str, str] = {}
    for match in _PROBE_RE.finditer(flat):
        index, typeset = int(match.group(1)), match.group(2).strip()
        if index < len(used) and typeset and "??" not in typeset:
            out[used[index]] = typeset
    return out


def engine_flag(src: str) -> str:
    """latexmk engine flag: a ``% !TEX program`` magic comment wins, else fontspec/xeCJK/unicode-math/ctex -> XeLaTeX."""
    head = src[:65536]
    match = re.search(r"(?im)^\s*%\s*!\s*TEX\s+(?:TS-)?program\s*=\s*(\w+)", head)
    if match:
        program = match.group(1).lower()
        if program in ("xelatex", "lualatex"):
            return "-" + program
        if program == "pdflatex":
            return "-pdf"
    code = "\n".join(line.split("%", 1)[0] for line in head.split("\n"))
    if re.search(r"\\usepackage(\[[^\]]*\])?\{[^}]*\b(fontspec|xeCJK|unicode-math|ctex)\b", code) \
            or re.search(r"\\documentclass(\[[^\]]*\])?\{ctex", code):
        return "-xelatex"
    return "-pdf"


def _group(text: str, index: int) -> tuple[str, int]:
    depth, start = 0, index
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start + 1:index], index + 1
        index += 1
    return text[start + 1:], len(text)


def _groups(text: str) -> list[str]:
    out: list[str] = []
    index = 0
    while index < len(text):
        if text[index] == "{":
            group, index = _group(text, index)
            out.append(group)
        else:
            index += 1
    return out


def clean(text: str) -> str:
    """Reduce a short LaTeX fragment from an .aux file (numbers, author names with accents) to plain text."""
    text = text.replace("\\nobreakspace {}", " ")
    text = re.sub(r"\\(ignorespaces|relax|protect|leavevmode|unskip|null)(?![A-Za-z])\s*", "", text)

    def accent(match: re.Match[str]) -> str:
        return unicodedata.normalize("NFC", (match.group(2) or match.group(3)) + _ACCENT[match.group(1)])

    text = re.sub(r"\\([`'^\"~=.])\s*(?:\{\\?([A-Za-z])\}|\\?([A-Za-z]))", accent, text)
    text = re.sub(r"\\([uvHckr])(?:\{\\?([A-Za-z])\}|\s+([A-Za-z]))", accent, text)
    text = text.replace("~", " ")
    text = re.sub(r"\\[&%_#$]", lambda m: m.group(0)[1], text)
    text = re.sub(r"\\[A-Za-z@]+\*?\s*", "", text)
    text = text.replace("{", "").replace("}", "")
    return re.sub(r"\s+", " ", text).strip()


def _aux_files(path: str, seen: set[str], *, root: str | None = None):
    real = os.path.realpath(path)
    base_root = os.path.realpath(root) if root is not None else os.path.dirname(real)
    if real != base_root and not real.startswith(base_root + os.sep):
        return
    if real in seen or not os.path.isfile(real):
        return
    seen.add(real)
    yield real
    try:
        text = Path(real).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    for match in re.finditer(r"\\@input\{([^}]+)\}", text):
        raw_ref = match.group(1).strip()
        if not raw_ref or os.path.isabs(raw_ref) or "\x00" in raw_ref:
            continue
        yield from _aux_files(os.path.join(os.path.dirname(real), raw_ref), seen, root=base_root)


def parse_aux(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Parse an .aux tree into {labels: {key: {n, t}}, cites: {key: {n[, y, s]}}, toc: [{k, n, t}]}."""
    labels: dict[str, dict[str, str]] = {}
    cites: dict[str, dict[str, str]] = {}
    toc: list[dict[str, str]] = []
    for item in _aux_files(os.fspath(path), set()):
        text = Path(item).read_text(encoding="utf-8", errors="replace")
        for match in re.finditer(r"\\newlabel\{", text):
            key, j = _group(text, match.end() - 1)
            if key.endswith("@cref") or j >= len(text) or text[j] != "{":
                continue
            value, _ = _group(text, j)
            groups = _groups(value)
            if not groups:
                continue
            anchor = groups[3] if len(groups) > 3 else ""
            labels[key] = {"n": clean(groups[0]), "t": anchor.split(".", 1)[0] if anchor else ""}
        for match in re.finditer(r"\\bibcite\{", text):
            key, j = _group(text, match.end() - 1)
            if j >= len(text) or text[j] != "{":
                continue
            value, _ = _group(text, j)
            groups = _groups(value)
            if len(groups) >= 3:
                cites[key] = {"n": clean(groups[0]), "y": clean(groups[1]), "s": clean(groups[2])}
            else:
                cites[key] = {"n": clean(value)}
        for match in re.finditer(r"\\@writefile\{toc\}\{\\contentsline\s*", text):
            if text[match.end():match.end() + 1] == "{":
                kind, j = _group(text, match.end())
            else:
                kind, j = "", match.end()
            if not kind or j >= len(text) or text[j] != "{":
                continue
            entry, _ = _group(text, j)
            numbered = re.match(r"\s*\\numberline\s*\{", entry)
            if not numbered:
                continue
            number, k = _group(entry, numbered.end() - 1)
            title = re.sub(r"\$[^$]*\$", " ", entry[k:])
            toc.append({"k": kind, "n": clean(number), "t": clean(title)})
    return {"labels": labels, "cites": cites, "toc": toc}


def cite_style(src: str) -> str:
    """natbib numeric vs author-year citation style from package options (author-year by default)."""
    code = "\n".join(line.split("%", 1)[0] for line in src.split("\n"))
    for match in re.finditer(r"\\usepackage\[([^\]]*)\]\{natbib\}|\\(?:setcitestyle|citestyle)\{([^}]*)\}", code):
        options = match.group(1) or match.group(2) or ""
        if re.search(r"\bnumbers?\b|\bsuper\b", options):
            return "numeric"
        if re.search(r"\bauthoryear\b", options):
            return "authoryear"
    return "authoryear"


def _log_errors(log_path: str | os.PathLike[str]) -> tuple[int, str]:
    """Count TeX error lines (``! ...`` or file:line: form) and return the first one."""
    try:
        lines = Path(log_path).read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return 0, ""
    errors = [line for line in lines if line.startswith("! ") or re.match(r"^[^\s:]+\.\w+:\d+: ", line)]
    return len(errors), (errors[0][:200] if errors else "")


def _fresh_existing_aux(main: str) -> str | None:
    """A user-built .aux beside the source, only when newer than every .tex/.bib/.sty/.cls/.bst in its tree."""
    aux = os.path.splitext(main)[0] + ".aux"
    if not os.path.isfile(aux):
        return None
    stamp = os.path.getmtime(aux)
    count = 0
    for dirpath, dirnames, filenames in os.walk(os.path.dirname(main)):
        dirnames[:] = [name for name in dirnames if not name.startswith(".")]
        for name in filenames:
            if name.endswith((".tex", ".bib", ".sty", ".cls", ".bst")):
                count += 1
                if count > 5000 or os.path.getmtime(os.path.join(dirpath, name)) > stamp:
                    return None
    return aux


def _read_text(path: str, limit: int | None = None) -> str:
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read(limit) if limit is not None else handle.read()


class TexBuilder:
    """Compile docs-root-relative .tex entry points with latexmk into per-document cache directories."""

    def __init__(
        self,
        source_root: Path | str,
        cache_root: Path | str,
        *,
        runner: _Runner = run_argv,
        wrap: Callable[[list[str]], list[str]] | None = None,
        latexmk: str | None = None,
        pdftotext: str | None = None,
        sandbox: bool | None = None,
    ) -> None:
        self._root = Path(os.path.realpath(source_root))
        cache = Path(cache_root).resolve()
        self._build_root = resolve_within_root(cache, "texbuild")
        if self._build_root != cache / "texbuild":
            raise ValueError("TeX build directory must not be redirected.")
        self._run = runner
        self._wrap = wrap
        self._latexmk = latexmk
        self._pdftotext = pdftotext
        self._sandbox = os.path.exists(SANDBOX_EXEC) if sandbox is None else sandbox

    def _find(self, explicit: str | None, name: str, dirs: Sequence[str]) -> str | None:
        if explicit:
            return explicit if os.access(explicit, os.X_OK) else None
        return shutil.which(name, path=os.pathsep.join((*dirs, os.environ.get("PATH", ""))))

    def _probe(self, pdf: Path, used: Sequence[str]) -> dict[str, str]:
        exe = self._find(self._pdftotext, "pdftotext", PDFTOTEXT_DIRS)
        if not exe or not pdf.is_file() or not used:
            return {}
        with TemporaryDirectory(prefix="mptex-") as scratch:
            work = Path(scratch).resolve()
            pages = None
            pdfinfo = shutil.which("pdfinfo", path=os.pathsep.join((str(Path(exe).parent), *PDFTOTEXT_DIRS)))
            if pdfinfo:
                info = self._run([pdfinfo, str(pdf)], cwd=work, timeout=15.0)
                found = re.search(r"^Pages:\s*(\d+)", info.stdout.decode("utf-8", "replace"), re.M)
                pages = int(found.group(1)) if found else None
            if pages and pages > 3:
                result = self._run([exe, "-raw", "-f", str(max(1, pages - 2)), str(pdf), str(work / "tail.txt")],
                                   cwd=work, timeout=60.0)
                tail = (work / "tail.txt").read_text(encoding="utf-8", errors="replace") \
                    if result.returncode == 0 and (work / "tail.txt").is_file() else ""
                if "TPRB0" in tail:
                    return _parse_probe_text(tail, used)
            result = self._run([exe, "-raw", str(pdf), str(work / "all.txt")], cwd=work, timeout=60.0)
            if result.returncode != 0 or not (work / "all.txt").is_file():
                return {}
            return _parse_probe_text((work / "all.txt").read_text(encoding="utf-8", errors="replace"), used)

    def build(self, main: str, *, calls: Sequence[str] = (), timeout: float = TIMEOUT_S) -> dict[str, Any]:
        """Compile ``main`` (docs-root-relative .tex) and return the legacy result dict; ValueError for a bad path."""
        if not isinstance(main, str) or not main:
            raise ValueError("Expected a relative TeX entry point path.")
        try:
            target = resolve_within_root(self._root, main)
        except ValueError as exc:
            raise ValueError("TeX entry point escapes the documents root.") from exc
        if target.suffix.lower() != ".tex" or not target.is_file():
            raise ValueError("Expected an existing .tex entry point.")
        if target.name.startswith("-"):
            raise ValueError("TeX entry point filename must not start with '-'.")
        path = str(target)
        started_mono = time.monotonic()
        out = self._build_root / hashlib.sha1(path.encode()).hexdigest()[:16]
        stem = target.stem
        result: dict[str, Any] = {"ok": False, "engine": None, "rc": None, "errors": 0}
        try:
            src = _read_text(path)
        except OSError:
            src = ""
        result["citestyle"] = cite_style(src)
        latexmk = self._find(self._latexmk, "latexmk", (TEXBIN,))
        if not latexmk:
            result["why"] = "no-latexmk"
        else:
            out.mkdir(parents=True, exist_ok=True, mode=0o700)
            engine = engine_flag(src)
            result["engine"] = engine.lstrip("-")
            env_path = TEXBIN + os.pathsep + os.environ.get("PATH", "")
            argv = ["/usr/bin/env", f"PATH={env_path}", "openin_any=p", "openout_any=p", latexmk, "-norc", engine,
                    "-interaction=nonstopmode", "-no-shell-escape", "-file-line-error", f"-outdir={out}"]
            pretex, used = pretex_for(calls)
            if pretex:
                argv.append(f"-usepretex={pretex}")
            started = time.time()
            with _LOCKS_GUARD:
                lock = _LOCKS[str(out)]
            with lock:
                # latexmk does not notice a changed pretex; a recorded fingerprint forces -g when it changes.
                stamp = out / ".tp-pretex"
                fingerprint = hashlib.sha1(pretex.encode()).hexdigest()
                try:
                    previous = stamp.read_text()
                except OSError:
                    previous = None
                if previous != fingerprint:
                    argv.append("-g")
                argv.extend(["--", target.name])
                if self._sandbox:
                    argv = [SANDBOX_EXEC, "-p", NO_NETWORK_PROFILE, *argv]
                if self._wrap is not None:
                    argv = self._wrap(argv)
                run = self._run(argv, cwd=target.parent, timeout=timeout)
                if run.timed_out:
                    result["why"] = "timeout"
                result["rc"] = run.returncode
                if result.get("why") != "timeout":
                    write_file_locked(stamp, fingerprint.encode(), mode="atomic", file_mode=0o600)
            result["errors"], result["first_error"] = _log_errors(out / f"{stem}.log")
            aux = out / f"{stem}.aux"
            if aux.is_file() and (result["rc"] == 0 or aux.stat().st_mtime >= started - 1) \
                    and result.get("why") != "timeout":
                result.update(parse_aux(aux))
                result["ok"] = True
                result["source"] = "compiled"
                result["calls"] = self._probe(out / f"{stem}.pdf", used)
                bbl = out / f"{stem}.bbl"
                if bbl.is_file():
                    result["bbl"] = _read_text(str(bbl), BBL_MAX)
            elif not result.get("why"):
                result["why"] = "failed"
        if not result["ok"]:
            existing = _fresh_existing_aux(path)
            if existing:
                result.update(parse_aux(existing))
                result["ok"] = True
                result["source"] = "existing"
                bbl = os.path.splitext(existing)[0] + ".bbl"
                if os.path.isfile(bbl) and os.path.getmtime(bbl) >= os.path.getmtime(existing) - 600:
                    result["bbl"] = _read_text(bbl, BBL_MAX)
        result["ms"] = int((time.monotonic() - started_mono) * 1000)
        return result


def _tree_usage(path: Path) -> tuple[int, float]:
    total, newest = 0, 0.0
    try:
        newest = path.lstat().st_mtime
    except OSError:
        return 0, 0.0
    for dirpath, _dirnames, filenames in os.walk(path):
        try:
            newest = max(newest, os.lstat(dirpath).st_mtime)
        except OSError:
            pass
        for name in filenames:
            try:
                st = os.lstat(os.path.join(dirpath, name))
            except OSError:
                continue
            total += st.st_size
            newest = max(newest, st.st_mtime)
    return total, newest


def texbuild_cache_sweep(cache_dir: Path | str, max_bytes: int = TEXBUILD_CACHE_KEEP,
                         busy_s: float = TEXBUILD_BUSY_S, now: float | None = None) -> int:
    """Cap the TeX build tree: delete least recently written build directories, skipping busy ones."""
    root = Path(cache_dir) / "texbuild"
    if not root.is_dir():
        return 0
    moment = time.time() if now is None else now
    entries: list[EvictionEntry] = []
    for child in root.iterdir():
        if child.is_symlink():
            continue
        if child.is_dir():
            size, newest = _tree_usage(child)
        else:
            st = child.lstat()
            size, newest = st.st_size, st.st_mtime
        entries.append(EvictionEntry(path=child, size=size, last_used=newest, evictable=(moment - newest >= busy_s)))
    victims = select_evictions_under_budget(entries, max_bytes=max_bytes, now=moment)
    for victim in victims:
        if victim.path.is_dir():
            shutil.rmtree(victim.path)
        else:
            victim.path.unlink()
    return len(victims)
