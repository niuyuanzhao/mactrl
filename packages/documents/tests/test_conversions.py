"""Conversions (Office, notebook, MHTML, EPUB) and preview source resolution, including fetch-before-convert."""

from __future__ import annotations

import asyncio
import io
import os
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from documents_testkit import FETCH, make_config, serve_app
from mpcore import fs
from mpcore.process import ProcessResult
from mpdocuments import conversion
from mpdocuments.bundle import DocumentsBundle
from mpdocuments.conversion import ConversionError, DocumentConverter, epub_to_markdown, xhtml_to_markdown
from mpdocuments.figures import FigureCache
from mpdocuments.icloud import ICloudFetcher
from mpdocuments.preview import DocumentPreview, PreviewError, doc_version
from mpworkspace.app import create_workspace_app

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
    wrapped_cmds: list[list[str]] = []

    def record_wrap(argv):
        wrapped_cmds.append(list(argv))
        return list(argv)

    converter = DocumentConverter(tmp_path, tmp_path / "cache", wrap=record_wrap)
    html = Path(converter.convert("page.mhtml", "mhtml_html").path).read_text(encoding="utf-8")
    assert "data:text/css;base64," in html
    assert 'src="https://cdn.example/remote.png"' in html
    assert len(wrapped_cmds) == 1 and any(arg.endswith("_mhtml.py") for arg in wrapped_cmds[0])


def test_dataless_office_document_is_materialized_before_conversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_config(tmp_path.resolve(), bundle_settings={"documents": {"soffice": "/opt/soffice"}})
    memo = config.docs_root / "memo.docx"
    memo.write_bytes(b"docx")
    events: list[str] = []
    stat_passive = fs.stat_passive

    def passive(path):
        if Path(path) == memo and not events:
            return SimpleNamespace(status="dataless")
        return stat_passive(path)

    class Fetcher(ICloudFetcher):
        def fetch_raw_error(self, path):
            events.append(f"materialize:{Path(path).name}")
            return None

    def runner(argv, *, cwd, timeout):
        events.append("convert")
        (Path(argv[argv.index("--outdir") + 1]) / "input.pdf").write_bytes(_PDF)
        return _ok(argv)

    monkeypatch.setattr(fs, "stat_passive", passive)

    async def exercise() -> None:
        fetcher = Fetcher(initializer=None)
        try:
            bundle = DocumentsBundle.from_workspace_config(config, runner=runner, fetcher=fetcher)
            app = create_workspace_app(config, bundles=(bundle,))
            async with serve_app(app) as (http, base):
                url = base + "/api/file?path=memo.docx&as=pdf"
                full = await http.fetch(url, headers=FETCH)
                assert events == ["materialize:memo.docx", "convert"]
                assert full.body == _PDF and full.headers["Content-Type"] == "application/pdf"
                assert full.headers["Content-Disposition"] == "inline"
                assert full.headers["X-Doc-Ver"] == doc_version(memo) and full.headers["X-Doc-Meta"]
                ranged = await http.fetch(url, headers={**FETCH, "Range": "bytes=0-4"})
                assert (ranged.code, ranged.body) == (206, b"%PDF-")
                assert ranged.headers["Content-Range"] == f"bytes 0-4/{len(_PDF)}"
                assert events == ["materialize:memo.docx", "convert"]
        finally:
            fetcher.close()

    asyncio.run(exercise())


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


def test_file_route_epub_and_svg_headers(tmp_path: Path) -> None:
    config = make_config(tmp_path.resolve())
    docs = config.docs_root
    (docs / "book.epub").write_bytes(_epub([("a.xhtml", "<body><p>Hello</p></body>")]))
    (docs / "art.svg").write_text("<svg/>", encoding="utf-8")
    (docs / "broken.epub").write_bytes(b"PK broken")

    async def exercise() -> None:
        app = create_workspace_app(config, bundles=(DocumentsBundle.from_workspace_config(config),))
        async with serve_app(app) as (http, base):
            url = base + "/api/file?path="
            epub = await http.fetch(url + "book.epub", headers=FETCH)
            assert epub.body == b"Hello" and epub.headers["Content-Type"] == "text/markdown; charset=utf-8"
            assert epub.headers["X-Doc-Ver"] == doc_version(docs / "book.epub") and epub.headers["X-Doc-Meta"]
            svg = await http.fetch(url + "art.svg", headers=FETCH)
            assert svg.body == b"<svg/>" and svg.headers["Content-Type"] == "image/svg+xml"
            assert svg.headers["X-Content-Type-Options"] == "nosniff"
            assert svg.headers["Content-Security-Policy"] == "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'"
            missing = await http.fetch(url + "missing.txt", headers=FETCH, raise_error=False)
            assert missing.code == 403
            broken = await http.fetch(url + "broken.epub", headers=FETCH, raise_error=False)
            assert broken.code == 415 and broken.headers["Content-Type"] == "text/plain; charset=utf-8"
            assert broken.body.decode() == "此书尚未从 iCloud 下载完成，请稍后再试\n"

    asyncio.run(exercise())


def test_epub_rejects_oversized_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mpdocuments import conversion

    monkeypatch.setattr(conversion, "_EPUB_MAX_ENTRY_BYTES", 64)
    book = tmp_path / "bomb.epub"
    book.write_bytes(_epub([("big.xhtml", "<body><p>" + ("A" * 200) + "</p></body>")]))
    with pytest.raises(ValueError, match="size limit"):
        conversion.epub_to_markdown(book)
