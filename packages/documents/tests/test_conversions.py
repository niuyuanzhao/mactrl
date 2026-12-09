"""Conversions (Office, notebook, MHTML, EPUB) and preview source resolution, including fetch-before-convert."""

from __future__ import annotations

import io
import os
import sys
import zipfile
from pathlib import Path

import pytest

from mpcore.process import ProcessResult
from mpdocuments import conversion
from mpdocuments.conversion import ConversionError, DocumentConverter, epub_to_markdown, xhtml_to_markdown
from mpdocuments.figures import FigureCache
from mpdocuments.icloud import ICloudFetcher
from mpdocuments.preview import DocumentPreview, PreviewError, doc_version

_PDF = b"%PDF-1.7\n1 0 obj<<>>endobj\n%%EOF\n"


def _ok(argv, stderr: bytes = b"") -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=0, stdout=b"", stderr=stderr, timed_out=False, duration_ms=1.0)


def _epub(chapters: list[tuple[str, str]], *, container: bool = True) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        if container:
            archive.writestr("META-INF/container.xml",
                             '<container><rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles></container>')
        items = "".join(f'<item href="{name}" id="c{i}" media-type="application/xhtml+xml"/>'
                        for i, (name, _) in enumerate(chapters))
        spine = "".join(f'<itemref idref="c{i}"/>' for i in range(len(chapters)))
        archive.writestr("OEBPS/content.opf", f"<package><manifest>{items}</manifest><spine>{spine}</spine></package>")
        for name, body in chapters:
            archive.writestr(f"OEBPS/{name}", body)
    return buf.getvalue()


def test_epub_markdown_matches_legacy_extraction() -> None:
    chapter = ("<html><head><style>p{}</style></head><body><h1>Title &amp; More</h1>"
               "<p>First <b>bold</b> and <em>soft</em>.</p><ul><li>one</li><li>two</li></ul>"
               "<p><b>版</b><b>权</b></p><script>x()</script></body></html>")
    # Expected value produced by the legacy implementation (including its emphasis-merge quirk).
    assert xhtml_to_markdown(chapter) == "# Title & More\n\nFirst bold and *soft*.\n\n- one\n- two版权"


def test_epub_conversion_reads_spine_order(tmp_path: Path) -> None:
    book = tmp_path / "book.epub"
    book.write_bytes(_epub([("b.xhtml", "<body><p>Second</p></body>"), ("a.xhtml", "<body><h2>First</h2></body>")]))
    assert epub_to_markdown(book) == "Second\n\n## First"
    converter = DocumentConverter(tmp_path, tmp_path / "cache", runner=lambda *a, **k: pytest.fail("no subprocess"))
    entry = converter.convert("book.epub", "epub_md")
    assert Path(entry.path).read_text(encoding="utf-8") == "Second\n\n## First"
    (tmp_path / "empty.epub").write_bytes(_epub([("a.xhtml", "<body></body>")], container=False))
    with pytest.raises(ValueError):
        converter.convert("empty.epub", "epub_md")
    (tmp_path / "bad.epub").write_bytes(b"not a zip")
    with pytest.raises(ConversionError):
        converter.convert("bad.epub", "epub_md")


def test_office_argv_is_sandboxed_macro_free_and_icloud_wrapped(tmp_path: Path) -> None:
    (tmp_path / "report.docx").write_bytes(b"docx bytes")
    seen: list[list[str]] = []

    def runner(argv, *, cwd, timeout):
        seen.append(list(argv))
        out = cwd / argv[argv.index("--outdir") + 1] if not os.path.isabs(argv[argv.index("--outdir") + 1]) \
            else Path(argv[argv.index("--outdir") + 1])
        (out / "input.pdf").write_bytes(_PDF)
        return _ok(argv)

    converter = DocumentConverter(tmp_path, tmp_path / "cache", runner=runner, soffice="/opt/soffice",
                                  wrap=lambda argv: ["WRAP", *argv], sandbox=True)
    entry = converter.convert("report.docx", "office_pdf")
    assert Path(entry.path).read_bytes() == _PDF
    argv = seen[0]
    assert argv[:4] == ["WRAP", conversion.SANDBOX_EXEC, "-p", conversion.NO_NETWORK_PROFILE]
    assert "/opt/soffice" in argv and "--norestore" in argv and "--nofirststartwizard" in argv
    if sys.platform == "darwin":
        assert "SAL_USE_VCLPLUGIN=osx" in argv
    profile_arg = next(a for a in argv if a.startswith("-env:UserInstallation="))
    profile = Path(profile_arg.split("=", 1)[1].removeprefix("file://"))
    assert "DisableMacrosExecution" in (profile / "user" / "registrymodifications.xcu").read_text()
    assert argv[-1] == "input.docx"
    # Cached: a second request does not run LibreOffice again.
    converter.convert("report.docx", "office_pdf")
    assert len(seen) == 1


def test_office_failure_reasons_are_user_facing(tmp_path: Path) -> None:
    (tmp_path / "deck.pptx").write_bytes(b"pptx")
    converter = DocumentConverter(tmp_path, tmp_path / "cache", soffice="/opt/soffice", sandbox=False,
                                  runner=lambda argv, **k: _ok(argv, b"warn\nsource file could not be loaded"))
    with pytest.raises(ConversionError, match=r"^LibreOffice 未生成 PDF\(rc=0\):source file could not be loaded$"):
        converter.convert("deck.pptx", "office_pdf")
    timed = DocumentConverter(tmp_path, tmp_path / "cache2", soffice="/opt/soffice", sandbox=False,
                              runner=lambda argv, **k: ProcessResult(argv=list(argv), returncode=None, stdout=b"",
                                                                     stderr=b"", timed_out=True, duration_ms=1.0))
    with pytest.raises(ConversionError, match="^转换超时（120s）$"):
        timed.convert("deck.pptx", "office_pdf")


def test_notebook_uses_lab_template_without_sanitizing(tmp_path: Path) -> None:
    (tmp_path / "nb.ipynb").write_text('{"cells": []}', encoding="utf-8")
    seen: list[list[str]] = []

    def runner(argv, *, cwd, timeout):
        seen.append(list(argv))
        out = Path(argv[argv.index("--output-dir") + 1])
        (out / "document.html").write_bytes(b"<html><script>widget()</script></html>")
        return _ok(argv)

    converter = DocumentConverter(tmp_path, tmp_path / "cache", runner=runner, nbconvert=["nbconvert-cli"],
                                  sandbox=False)
    entry = converter.convert("nb.ipynb", "notebook_html")
    assert b"<script>widget()</script>" in Path(entry.path).read_bytes()
    assert seen[0][:5] == ["nbconvert-cli", "--to", "html", "--template", "lab"]
    assert "--sanitize-html" not in seen[0] and seen[0][-1] == "input.ipynb"


def test_mhtml_inlines_archived_parts_and_keeps_unarchived_references(tmp_path: Path) -> None:
    archive = (
        "MIME-Version: 1.0\r\nContent-Type: multipart/related; boundary=\"B\"\r\n\r\n"
        "--B\r\nContent-Type: text/html\r\nContent-Location: https://site.example/page\r\n\r\n"
        "<html><head><link rel=stylesheet href=\"s.css\"></head><body>"
        "<img src=\"https://cdn.example/remote.png\"><a href=\"javascript:void(0)\">x</a></body></html>\r\n"
        "--B\r\nContent-Type: text/css\r\nContent-Location: https://site.example/s.css\r\n\r\n"
        "body{color:red}\r\n--B--\r\n"
    )
    (tmp_path / "page.mhtml").write_text(archive, encoding="utf-8")
    converter = DocumentConverter(tmp_path, tmp_path / "cache")
    html = Path(converter.convert("page.mhtml", "mhtml_html").path).read_text(encoding="utf-8")
    assert "data:text/css;base64," in html
    assert 'src="https://cdn.example/remote.png"' in html


class _Fetcher(ICloudFetcher):
    """Fake fetcher recording which paths were materialized and when."""

    def __init__(self, dataless: set[Path], events: list[str]) -> None:
        super().__init__(initializer=None)
        self.dataless = {p.resolve() for p in dataless}
        self.events = events

    def ensure_local(self, path, *, timeout: float = 45.0):
        resolved = Path(path).resolve()
        if resolved in self.dataless:
            self.events.append(f"materialize:{resolved.name}")
            self.dataless.discard(resolved)
        return None


def test_dataless_office_document_is_materialized_before_conversion(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "memo.docx").write_bytes(b"docx")
    events: list[str] = []

    def runner(argv, *, cwd, timeout):
        events.append("convert")
        (Path(argv[argv.index("--outdir") + 1]) / "input.pdf").write_bytes(_PDF)
        return _ok(argv)

    converter = DocumentConverter(docs, tmp_path / "cache", runner=runner, soffice="/opt/soffice", sandbox=False)
    fetcher = _Fetcher({docs / "memo.docx"}, events)
    preview = DocumentPreview(docs, tmp_path / "cache", converter=converter, fetcher=fetcher,
                              figure_cache=FigureCache(docs.resolve(), tmp_path / "cache"))
    source = preview.pdf_source("memo.docx")
    assert events == ["materialize:memo.docx", "convert"]
    assert (source.figure_cache.root / source.source).read_bytes() == _PDF
    variant = preview.file_variant("memo.docx", as_pdf=True)
    assert variant is not None and variant.content_type == "application/pdf"
    assert variant.headers["X-Doc-Ver"] == doc_version(docs / "memo.docx")
    assert variant.path is not None and variant.path.read_bytes() == _PDF


def test_pdf_source_status_codes(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "paper.pdf").write_bytes(_PDF)
    (docs / "notes.txt").write_text("x", encoding="utf-8")
    (docs / "cloud.pdf").write_bytes(_PDF)

    class Failing(ICloudFetcher):
        def ensure_local(self, path, *, timeout: float = 45.0):
            return "This file is in iCloud and could not be downloaded: offline\n" if Path(path).name == "cloud.pdf" \
                else None

    preview = DocumentPreview(docs, tmp_path / "cache", converter=DocumentConverter(docs, tmp_path / "cache"),
                              fetcher=Failing(initializer=None),
                              figure_cache=FigureCache(docs.resolve(), tmp_path / "cache"))
    assert preview.pdf_source("paper.pdf").source == "paper.pdf"
    for rel, status in (("missing.pdf", 400), ("notes.txt", 400), ("../x.pdf", 400), ("cloud.pdf", 502)):
        with pytest.raises(PreviewError) as caught:
            preview.pdf_source(rel)
        assert caught.value.status == status, rel
    with pytest.raises(PreviewError) as changed:
        preview.pdf_source("paper.pdf", want_ver="1-2")
    assert changed.value.status == 409 and changed.value.reason == "changed"
    assert preview.pdf_source("paper.pdf", want_ver=doc_version(docs / "paper.pdf")).source == "paper.pdf"


def test_file_variant_epub_and_svg_headers(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "book.epub").write_bytes(_epub([("a.xhtml", "<body><p>Hello</p></body>")]))
    (docs / "art.svg").write_text("<svg/>", encoding="utf-8")
    (docs / "broken.epub").write_bytes(b"PK broken")
    preview = DocumentPreview(docs, tmp_path / "cache", converter=DocumentConverter(docs, tmp_path / "cache"),
                              fetcher=ICloudFetcher(initializer=None),
                              figure_cache=FigureCache(docs.resolve(), tmp_path / "cache"))
    epub = preview.file_variant("book.epub", as_pdf=False)
    assert epub is not None and epub.body == b"Hello" and epub.content_type == "text/plain; charset=utf-8"
    svg = preview.file_variant("art.svg", as_pdf=False)
    assert svg is not None and svg.headers["Content-Security-Policy"].startswith("sandbox;")
    assert preview.file_variant("missing.txt", as_pdf=False) is None
    with pytest.raises(PreviewError) as caught:
        preview.file_variant("broken.epub", as_pdf=False)
    assert caught.value.status == 415
