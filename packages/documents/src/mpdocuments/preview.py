"""Preview source resolution: iCloud materialization, Office-to-PDF reuse of the PDF pipeline, EPUB text."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import stat
import zipfile

from mpcore.fs import resolve_within_root
from mpdocuments.catalog import message
from mpdocuments.conversion import OFFICE_EXTENSIONS, ConversionError, DocumentConverter
from mpdocuments.figures import FigureCache
from mpdocuments.icloud import ICloudFetcher

SVG_DOCUMENT_CSP = "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'"


class PreviewError(Exception):
    """A preview source cannot be served: HTTP status plus a short user-facing reason."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


@dataclass(frozen=True)
class PdfSource:
    """A PDF to render: a FigureCache rooted where the PDF lives plus the PDF's relative name."""

    figure_cache: FigureCache
    source: str
    original: Path


@dataclass(frozen=True)
class FileVariant:
    """A documents-specific /api/file response: stream ``path`` or send ``body`` with these headers."""

    content_type: str
    headers: dict[str, str] = field(default_factory=dict)
    path: Path | None = None
    body: bytes | None = None
    etag_ver: str = ""


def doc_version(path: Path | str) -> str:
    """The document's current version string ``<mtime_ns>-<size>``; empty when it cannot be stat'ed."""
    try:
        st = os.stat(path)
    except OSError:
        return ""
    return f"{st.st_mtime_ns}-{st.st_size}"


def _doc_meta(st: os.stat_result) -> str:
    """The X-Doc-Meta identity ``dev-ino-mtime_ns-ctime_ns-size`` of a stat result."""
    return f"{st.st_dev}-{st.st_ino}-{st.st_mtime_ns}-{st.st_ctime_ns}-{st.st_size}"


def epub_error(exc: Exception) -> PreviewError:
    """Map an EPUB conversion failure to the 415 response: an unreadable zip usually is an iCloud placeholder."""
    cause = exc.__cause__ if isinstance(exc, ConversionError) and exc.__cause__ is not None else exc
    if isinstance(cause, zipfile.BadZipFile):
        return PreviewError(415, message("epub.not_downloaded"))
    return PreviewError(415, message("epub.parse_failed", error=type(cause).__name__))


class DocumentPreview:
    """Owner of the preview-side transformations shared by /api/file and every PDF-derived route."""

    def __init__(
        self,
        docs_root: Path | str,
        cache_dir: Path | str,
        *,
        converter: DocumentConverter,
        fetcher: ICloudFetcher,
        figure_cache: FigureCache,
    ) -> None:
        self._root = Path(os.path.realpath(docs_root))
        self._cache_dir = Path(cache_dir)
        self._converter = converter
        self._fetcher = fetcher
        self._figures = figure_cache
        self._derived: dict[Path, FigureCache] = {}

    @property
    def fetcher(self) -> ICloudFetcher:
        """The iCloud fetcher used before every read."""
        return self._fetcher

    def resolve(self, rel_path: object) -> tuple[Path, str] | None:
        """Resolve a docs-root-relative path to (realpath, canonical relative path) when it is a regular file."""
        if not isinstance(rel_path, str) or not rel_path:
            return None
        try:
            target = resolve_within_root(self._root, rel_path)
        except ValueError:
            return None
        try:
            if not stat.S_ISREG(os.stat(target).st_mode):
                return None
        except OSError:
            return None
        return target, target.relative_to(self._root).as_posix()

    def ensure_local(self, path: Path) -> None:
        """Materialize an iCloud placeholder before reading; raises PreviewError(502) when it fails."""
        error = self._fetcher.ensure_local(path)
        if error:
            raise PreviewError(502, error)

    def _figure_cache_for(self, artifact: Path) -> FigureCache:
        parent = artifact.parent
        cache = self._derived.get(parent)
        if cache is None:
            cache = FigureCache(parent, self._cache_dir, runner=self._figures._run)
            self._derived[parent] = cache
        return cache

    def pdf_source(self, rel_path: object, want_ver: str = "") -> PdfSource:
        """Map a PDF or Office document to the PDF to render (400 path, 409 changed, 502 iCloud/convert)."""
        resolved = self.resolve(rel_path)
        if resolved is None:
            raise PreviewError(400, "path")
        target, canon = resolved
        ext = target.suffix.lower()
        if ext != ".pdf" and ext not in OFFICE_EXTENSIONS:
            raise PreviewError(400, "path")
        self.ensure_local(target)
        if want_ver and doc_version(target) != want_ver:
            raise PreviewError(409, "changed")
        if ext == ".pdf":
            return PdfSource(self._figures, canon, target)
        try:
            artifact = Path(self._converter.convert(canon, "office_pdf").path)
        except (ConversionError, TimeoutError, RuntimeError, ValueError) as exc:
            raise PreviewError(502, str(exc)) from exc
        return PdfSource(self._figure_cache_for(artifact), artifact.name, target)

    def file_variant(self, rel_path: str, *, as_pdf: bool) -> FileVariant | None:
        """Return the Office-as-PDF or EPUB-as-Markdown response for /api/file, or None for plain serving.

        The caller has already materialized the file (ensure_local) and handles download/Range/ETag.
        """
        resolved = self.resolve(rel_path)
        if resolved is None:
            return None
        target, canon = resolved
        ext = target.suffix.lower()
        st = os.stat(target)
        ver = f"{st.st_mtime_ns}-{st.st_size}"
        headers = {"X-Doc-Ver": ver, "X-Doc-Meta": _doc_meta(st)}
        if ext in OFFICE_EXTENSIONS and as_pdf:
            source = self.pdf_source(rel_path)
            pdf = source.figure_cache.root / source.source
            return FileVariant("application/pdf", {**headers, "Content-Disposition": "inline"}, path=pdf,
                               etag_ver=ver)
        if ext == ".epub":
            try:
                artifact = self._converter.convert(canon, "epub_md")
            except (ConversionError, ValueError) as exc:
                raise epub_error(exc) from exc
            return FileVariant("text/plain; charset=utf-8", headers, body=Path(artifact.path).read_bytes())
        if ext == ".svg":
            return FileVariant("image/svg+xml", {**headers, "X-Content-Type-Options": "nosniff",
                                                 "Content-Security-Policy": SVG_DOCUMENT_CSP},
                               path=target, etag_ver=ver)
        return None
