"""Versioned document conversions (Office to PDF, notebook/MHTML to HTML, EPUB to Markdown) into immutable artifacts."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import functools
import html
from importlib.metadata import PackageNotFoundError, version as _pkg_version
import os
from pathlib import Path
import posixpath
import re
import shutil
import sys
from tempfile import TemporaryDirectory
import threading
from typing import Any
import zipfile

from mpcore.cache import ArtifactEntry
from mpcore.fs import write_file_locked
from mpcore.process import ProcessResult, run_argv
from mpdocuments.catalog import message

from ._artifacts import (
    _Runner, _artifact_cache, _key, _read_product, _regular_source, _require_pdf,
    _source_stamp, _stage_and_publish,
)

OFFICE_EXTENSIONS = frozenset({".docx", ".doc", ".odt", ".rtf", ".pptx", ".ppt", ".odp"})
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
# Deny only remote IP egress: LibreOffice's own IPC uses Unix domain sockets.
NO_NETWORK_PROFILE = "(version 1)(allow default)(deny network-outbound (remote ip))"
_MACRO_PROFILE_XCU = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry"
           xmlns:xs="http://www.w3.org/2001/XMLSchema"
           xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
<item oor:path="/org.openoffice.Office.Common/Security/Scripting">
  <prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop>
</item>
</oor:items>
"""
# Exit statuses of the _mhtml.py converter for its two user-facing failures.
_MHTML_NO_HTML, _MHTML_TOO_LARGE = 3, 4
_EPUB_MAX_CHAPTERS = 2000
_EPUB_MAX_ENTRY_BYTES = 16 * 1024 * 1024
_EPUB_MAX_TOTAL_BYTES = 64 * 1024 * 1024
_SOFFICE_CANDIDATES = ("/opt/homebrew/bin/soffice", "/Applications/LibreOffice.app/Contents/MacOS/soffice")


def _find_soffice() -> str | None:
    """Locate the LibreOffice binary on PATH or in the standard Homebrew/application locations."""
    for candidate in (shutil.which("soffice"), *_SOFFICE_CANDIDATES):
        if candidate and os.access(candidate, os.X_OK):
            return candidate
    return None


@functools.lru_cache(maxsize=1)
def _nbconvert_version() -> str:
    try:
        return _pkg_version("nbconvert")
    except PackageNotFoundError:
        return "?"


def _subprocess_pythonpath() -> str:
    """Build a PYTHONPATH keeping the current process's non-cwd package paths (e.g. Homebrew libexec)."""
    entries: list[str] = []
    seen: set[str] = set()
    raw_env = os.environ.get("PYTHONPATH", "")
    candidates = [p for p in raw_env.split(os.pathsep) if p] + [
        p for p in sys.path if p and os.path.isabs(p)
    ]
    pkg_parent = str(Path(__file__).resolve().parents[1])
    candidates.insert(0, pkg_parent)
    for item in candidates:
        norm = os.path.normpath(item)
        if norm not in seen and os.path.isdir(norm):
            seen.add(norm)
            entries.append(norm)
    return os.pathsep.join(entries)


def _jupyter_path_env() -> str | None:
    """Prepend <pkg_parent>/share/jupyter (when present next to mpdocuments) to JUPYTER_PATH."""
    share_jupyter = Path(__file__).resolve().parents[1] / "share" / "jupyter"
    if not share_jupyter.is_dir():
        return None
    existing = os.environ.get("JUPYTER_PATH", "")
    parts = [str(share_jupyter)] + [p for p in existing.split(os.pathsep) if p and p != str(share_jupyter)]
    return os.pathsep.join(parts)


@dataclass(frozen=True)
class _Profile:
    input_suffix: str | None
    suffix: str
    version: str
    media_type: str
    timeout: float


_PROFILES = {
    "office_pdf": _Profile(None, ".pdf", "office-pdf-v2", "application/pdf", 120.0),
    "notebook_html": _Profile(".ipynb", ".html", "nb-lab", "text/html", 60.0),
    "mhtml_html": _Profile(".mhtml", ".html", "mhtml-v1", "text/html", 60.0),
    "epub_md": _Profile(".epub", ".md", "epub-md-v1", "text/markdown", 60.0),
}

_XHTML_BODY_RE = re.compile(r"<body[^>]*>(.*)</body>", re.S | re.I)
_XHTML_DROP_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.S | re.I)
_XHTML_H_RES = [(level, re.compile(rf"<h{level}\b[^>]*>(.*?)</h{level}>", re.S | re.I)) for level in range(1, 7)]
_XHTML_LI_RE = re.compile(r"<li\b[^>]*>(.*?)</li>", re.S | re.I)
_XHTML_B_RE = re.compile(r"<(b|strong)\b[^>]*>(.*?)</\1>", re.S | re.I)
_XHTML_I_RE = re.compile(r"<(i|em)\b[^>]*>(.*?)</\1>", re.S | re.I)
_XHTML_MERGE_B_RE = re.compile(r"\*\*\s*\*\*")
_XHTML_MERGE_I_RE = re.compile(r"(?<!\*)\*\s*\*(?!\*)")
_XHTML_BR_RE = re.compile(r"</p\s*>|<br\s*/?>|</div\s*>", re.I)
_XHTML_TAG_RE = re.compile(r"<[^>]+>")
_XHTML_SP_RE = re.compile(r"[ \t]+")
_XHTML_NL_RE = re.compile(r"\n{3,}")


def xhtml_to_markdown(doc: str) -> str:
    """Convert one EPUB XHTML chapter to Markdown (headings, paragraphs, lists, emphasis) tolerantly."""
    match = _XHTML_BODY_RE.search(doc)
    text = match.group(1) if match else doc
    text = _XHTML_DROP_RE.sub("", text)
    for level, pattern in _XHTML_H_RES:
        text = pattern.sub(lambda m, level=level: "\n\n" + "#" * level + " " + m.group(1) + "\n\n", text)
    text = _XHTML_LI_RE.sub(r"\n- \1", text)
    text = _XHTML_B_RE.sub(r"**\2**", text)
    text = _XHTML_I_RE.sub(r"*\2*", text)
    # Some exporters wrap every character in its own emphasis tag; merge adjacent markers.
    text = _XHTML_MERGE_B_RE.sub("", text)
    text = _XHTML_MERGE_I_RE.sub("", text)
    text = _XHTML_BR_RE.sub("\n\n", text)
    text = _XHTML_TAG_RE.sub("", text)
    text = html.unescape(text)
    text = _XHTML_SP_RE.sub(" ", text)
    text = _XHTML_NL_RE.sub("\n\n", text)
    return text.strip()


def _read_zip_bounded(archive: zipfile.ZipFile, member: str, max_bytes: int) -> bytes:
    info = archive.getinfo(member)
    if info.file_size > max_bytes:
        raise ValueError("EPUB entry exceeds size limit.")
    with archive.open(info, "r") as handle:
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("EPUB entry exceeds size limit.")
    return data


def epub_to_markdown(path: Path | str) -> str:
    """Extract an EPUB's spine chapters in reading order as Markdown (regex-tolerant of invalid XHTML)."""
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        opf_path = None
        if "META-INF/container.xml" in names:
            container = _read_zip_bounded(archive, "META-INF/container.xml", _EPUB_MAX_ENTRY_BYTES).decode("utf-8", "replace")
            found = re.search(r'full-path="([^"]+)"', container)
            if found:
                opf_path = found.group(1)
        if not opf_path or opf_path not in names:
            candidates = [name for name in names if name.lower().endswith(".opf")]
            if not candidates:
                raise ValueError("No .opf package document found; not a valid EPUB.")
            opf_path = candidates[0]
        opf = _read_zip_bounded(archive, opf_path, _EPUB_MAX_ENTRY_BYTES).decode("utf-8", "replace")
        base = posixpath.dirname(opf_path)
        manifest: dict[str, str] = {}
        for tag in re.findall(r"<item\b[^>]*>", opf):
            item_id = re.search(r'\bid="([^"]+)"', tag)
            href = re.search(r'\bhref="([^"]+)"', tag)
            if item_id and href:
                manifest[item_id.group(1)] = html.unescape(href.group(1))
        spine = re.findall(r"<itemref\b[^>]*\bidref=\"([^\"]+)\"", opf)
        if not spine:
            raise ValueError("The EPUB spine is empty.")
        if len(spine) > _EPUB_MAX_CHAPTERS:
            raise ValueError("EPUB spine exceeds chapter limit.")
        chapters: list[str] = []
        total_bytes = 0
        for spine_id in spine:
            href = manifest.get(spine_id)
            if not href:
                continue
            full = posixpath.normpath(posixpath.join(base, href)) if base else href
            if full not in names:
                full = full.split("#")[0]
                if full not in names:
                    continue
            try:
                remaining = _EPUB_MAX_TOTAL_BYTES - total_bytes
                if remaining <= 0:
                    raise ValueError("EPUB total decompressed size exceeds limit.")
                raw_chapter = _read_zip_bounded(archive, full, min(_EPUB_MAX_ENTRY_BYTES, remaining))
                total_bytes += len(raw_chapter)
                chapters.append(xhtml_to_markdown(raw_chapter.decode("utf-8", "replace")))
            except (KeyError, zipfile.BadZipFile, OSError):
                continue
    markdown = "\n\n".join(chapter for chapter in chapters if chapter.strip())
    if not markdown.strip():
        raise ValueError("No body text could be extracted from the EPUB.")
    return markdown


class ConversionError(RuntimeError):
    """A conversion failed; the message is a short, user-facing reason."""


def _tail(result: ProcessResult, limit: int = 160) -> str:
    lines = result.stderr.decode("utf-8", "replace").strip().splitlines()
    return lines[-1][:limit] if lines else ""


class DocumentConverter:
    """Run an explicit conversion profile for a regular source under the configured root."""

    def __init__(
        self,
        source_root: Path | str,
        cache_root: Path | str,
        *,
        runner: _Runner = run_argv,
        soffice: str | None = None,
        nbconvert: Sequence[str] | None = None,
        wrap: Callable[[list[str]], list[str]] | None = None,
        sandbox: bool | None = None,
    ) -> None:
        self._root = Path(os.path.realpath(source_root))
        self._cache_root = Path(cache_root).resolve()
        self._cache = _artifact_cache(self._cache_root, "conversions")
        self._run = runner
        self._soffice = soffice
        self._nbconvert = list(nbconvert) if nbconvert else [sys.executable, "-m", "nbconvert"]
        self._wrap = wrap
        self._sandbox = os.path.exists(SANDBOX_EXEC) if sandbox is None else sandbox
        self._office_lock = threading.Lock()

    def _guard(self, argv: list[str]) -> list[str]:
        if self._sandbox:
            argv = [SANDBOX_EXEC, "-p", NO_NETWORK_PROFILE, *argv]
        return self._wrap(argv) if self._wrap is not None else argv

    def _office_profile(self) -> Path:
        profile = self._cache_root / "lo-profile"
        user = profile / "user"
        user.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_file_locked(user / "registrymodifications.xcu", _MACRO_PROFILE_XCU.encode("utf-8"),
                          mode="atomic", file_mode=0o600)
        return profile

    def _office(self, directory: Path, input_name: str) -> bytes:
        exe = self._soffice or _find_soffice()
        if not exe:
            raise ConversionError(message("office.no_soffice"))
        cmd = [
            exe, "--headless", "--norestore", "--nologo", "--nolockcheck", "--nodefault", "--nofirststartwizard",
            f"-env:UserInstallation={self._office_profile().as_uri()}",
            "--convert-to", "pdf", "--outdir", str(directory / "out"), input_name,
        ]
        if sys.platform == "darwin":
            cmd = ["/usr/bin/env", "SAL_USE_VCLPLUGIN=osx", *cmd]
        argv = self._guard(cmd)
        (directory / "out").mkdir()
        with self._office_lock:
            result = self._run(argv, cwd=directory, timeout=_PROFILES["office_pdf"].timeout)
        if result.timed_out:
            raise ConversionError(message("office.timeout", seconds=int(_PROFILES["office_pdf"].timeout)))
        made = directory / "out" / (Path(input_name).stem + ".pdf")
        if not made.is_file() or made.stat().st_size == 0:
            raise ConversionError(message("office.no_pdf", rc=result.returncode, tail=_tail(result, 120)))
        return _require_pdf(_read_product(directory / "out", made.name))

    def _notebook(self, directory: Path, input_name: str) -> bytes:
        cmd = [
            *self._nbconvert, "--to", "html", "--template", "lab", "--ExecutePreprocessor.enabled=False",
            "--output", "document", "--output-dir", str(directory / "out"), input_name,
        ]
        jpath = _jupyter_path_env()
        if jpath is not None:
            cmd = ["/usr/bin/env", f"JUPYTER_PATH={jpath}", *cmd]
        argv = self._guard(cmd)
        (directory / "out").mkdir()
        result = self._run(argv, cwd=directory, timeout=_PROFILES["notebook_html"].timeout)
        if result.timed_out:
            raise ConversionError(message("nbconvert.timeout", seconds=int(_PROFILES["notebook_html"].timeout)))
        if result.returncode != 0 or not (directory / "out" / "document.html").is_file():
            raise ConversionError(message("nbconvert.failed", rc=result.returncode, tail=_tail(result)))
        return _read_product(directory / "out", "document.html")

    def _mhtml(self, directory: Path, input_name: str) -> bytes:
        script = str(Path(__file__).with_name("_mhtml.py").resolve())
        py_path = _subprocess_pythonpath()
        # -B -P isolates CWD/script-dir without dropping PYTHONPATH (needed under Homebrew --target=libexec).
        cmd = [sys.executable, "-B", "-P", script, input_name, str(directory / "document.html")]
        if py_path:
            cmd = ["/usr/bin/env", f"PYTHONPATH={py_path}", *cmd]
        argv = self._guard(cmd)
        result = self._run(argv, cwd=directory, timeout=_PROFILES["mhtml_html"].timeout)
        if result.timed_out:
            raise ConversionError(message("mhtml.timeout", seconds=int(_PROFILES["mhtml_html"].timeout)))
        if result.returncode == _MHTML_NO_HTML:
            raise ConversionError(message("mhtml.no_html"))
        if result.returncode == _MHTML_TOO_LARGE:
            raise ConversionError(message("mhtml.too_large", max_mb=64))
        if result.returncode != 0 or not (directory / "document.html").is_file():
            raise ConversionError(message("mhtml.failed", tail=_tail(result)))
        return _read_product(directory, "document.html")

    def _profile_version(self, profile: str, spec: _Profile) -> str:
        if profile == "notebook_html":
            return f"nb-lab-{_nbconvert_version()}"
        return spec.version

    def convert(self, source: str, profile: str) -> ArtifactEntry:
        """Return the immutable artifact or raise without publishing a failed conversion."""
        if profile not in _PROFILES:
            raise ValueError("Unknown document conversion profile.")
        spec = _PROFILES[profile]
        with _regular_source(self._root, source) as handle:
            return self._convert_open(self._root, source, handle, profile, spec)

    def convert_path(self, target: Path, profile: str) -> ArtifactEntry:
        """Convert an existing regular file at an arbitrary path while sharing this converter's lock and cache."""
        if profile not in _PROFILES:
            raise ValueError("Unknown document conversion profile.")
        spec = _PROFILES[profile]
        real_target = Path(os.path.realpath(target))
        with _regular_source(real_target.parent, real_target.name) as handle:
            return self._convert_open(real_target.parent, real_target.name, handle, profile, spec)

    def _convert_open(
        self, root: Path, source: str, handle: Any, profile: str, spec: _Profile,
    ) -> ArtifactEntry:
        stamp = _source_stamp(handle)
        identity = _key(str(root / source), *stamp, profile, self._profile_version(profile, spec))
        suffix = spec.input_suffix or Path(source).suffix.lower()
        if spec.input_suffix is None and suffix not in OFFICE_EXTENSIONS:
            raise ValueError("Expected a supported office filename extension.")
        if profile == "mhtml_html" and Path(source).suffix.lower() == ".mht":
            suffix = ".mht"

        def produce(directory: Path, input_name: str) -> bytes:
            if profile == "office_pdf":
                return self._office(directory, input_name)
            if profile == "notebook_html":
                return self._notebook(directory, input_name)
            if profile == "mhtml_html":
                return self._mhtml(directory, input_name)
            try:
                return epub_to_markdown(directory / input_name).encode("utf-8")
            except zipfile.BadZipFile as exc:
                raise ConversionError(f"EPUB parse failed: {type(exc).__name__}") from exc

        return _stage_and_publish(
            self._cache, root, source, handle, stamp, key=identity,
            meta={"media_type": spec.media_type, "suffix": spec.suffix},
            scratch_prefix="mpdocuments-", input_name="input" + suffix, produce=produce,
        )
