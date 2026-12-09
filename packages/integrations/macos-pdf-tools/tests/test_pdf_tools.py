"""Unit tests for SVG path folding, PDF export fallback, and Okular PrintBridge."""

from __future__ import annotations

import io
from pathlib import Path
from shutil import rmtree

from lxml import etree
from pypdf import PdfWriter
import pytest

from macos_pdf_tools.inkscape import export_pdf_with_fallback, fold_svg_safe
from macos_pdf_tools.okular import PrintBridge
from mpcore.process import ProcessResult

_SVG = "http://www.w3.org/2000/svg"


def _process(argv, code: int = 0, *, timed_out: bool = False) -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=code, stdout=b"", stderr=b"", timed_out=timed_out, duration_ms=0)


def _minimal_pdf() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


_PDF = _minimal_pdf()
_TRUNCATED_PDF = b"%PDF-1.4\n"


def test_fold_svg_preserves_path_styles_and_avoids_existing_ids() -> None:
    original = f'''<svg xmlns="{_SVG}"><g id="mp-fold-0">
        <path d="M0 0L1 1" fill="red"/><path d="M0 0L1 1" transform="translate(10,0)"/>
        <path d="M9 9L8 8"/></g></svg>'''.encode()
    result = fold_svg_safe(original)
    root = etree.fromstring(result.svg_bytes)
    ns = {"s": _SVG, "x": "http://www.w3.org/1999/xlink"}
    assert result.folded_count == 2 and result.fallback_reason is None
    assert root.xpath("s:defs/s:path/@d", namespaces=ns) == ["M0 0L1 1"]
    assert root.xpath("s:g/s:use/@x:href", namespaces=ns) == ["#mp-fold-1"] * 2
    assert root.xpath("s:g/s:use/@fill", namespaces=ns) == ["red"]
    assert root.xpath("s:g/s:use/@transform", namespaces=ns) == ["translate(10,0)"]
    assert root.xpath("s:g/s:path/@d", namespaces=ns) == ["M9 9L8 8"]


@pytest.mark.parametrize("body", [
    '<path clip-path="url(#missing)" d="M0 0L1 1"/>',
    '<defs><clipPath id="clip"><use href="#shape"/></clipPath></defs><path id="shape" clip-path="url(#clip)"/>',
    '<path style="clip-path:url(#clip)" d="M0 0L1 1"/>',
    '<style>path {display:none}</style>',
])
def test_fold_svg_returns_exact_original_for_unsafe_contexts(body: str) -> None:
    source = f'<svg xmlns="{_SVG}">{body}<path d="M0 0L1 1"/><path d="M0 0L1 1"/></svg>'.encode()
    result = fold_svg_safe(source)
    assert result.svg_bytes == source and result.folded_count == 0
    assert result.fallback_reason


@pytest.mark.parametrize("data", [
    b'<!DOCTYPE svg [<!ENTITY ext SYSTEM "file:///nonexistent">]><svg>&ext;</svg>',
    '<!DOCTYPE svg SYSTEM "https://example.invalid/svg.dtd"><svg/>'.encode("utf-16"),
    b'<!ENTITY ext "unsafe"><svg/>',
    b'<svg><path></svg>',
])
def test_fold_svg_rejects_unsafe_xml(data: bytes) -> None:
    with pytest.raises(ValueError):
        fold_svg_safe(data)


@pytest.mark.parametrize(("body", "fast_fails", "engines"), [
    ("<path/>", False, ["cairosvg"]),
    ("<path/>", True, ["cairosvg", "inkscape"]),
    ('<path filter="url(#filter)"/>', False, ["inkscape"]),
    ('<path mask="url(#mask)"/>', False, ["inkscape"]),
    ('<path clip-path="url(#clip)"/>', False, ["inkscape"]),
    ("<clipPath/>", False, ["inkscape"]),
    ('<path id="shape"/><use href="#shape"/>', False, ["cairosvg"]),
    ('<path id="shape"/><use xmlns:xlink="http://www.w3.org/1999/xlink" xlink:href="#shape"/>', False, ["cairosvg"]),
    ('<use href="https://assets.example.invalid/image.svg#shape"/>', False, ["inkscape"]),
    ('<use href="relative.svg#shape"/>', False, ["inkscape"]),
    ('<use href="#shape" xml:base="file:///tmp/other.svg"/>', False, ["inkscape"]),
    ('<use xmlns:xlink="http://www.w3.org/1999/xlink" href="#shape" xlink:href="#other"/>', False, ["inkscape"]),
])
def test_pdf_export_selects_engine_and_cleans_staging(
    tmp_path: Path, body: str, fast_fails: bool, engines: list[str],
) -> None:
    svg = tmp_path / "a.svg"
    out = tmp_path / "a.pdf"
    svg.write_text(f'<svg xmlns="{_SVG}">{body}</svg>')
    calls = []
    staged = []

    def runner(argv):
        calls.append(argv[0])
        if argv[0] == "cairosvg":
            path = Path(argv[argv.index("-o") + 1])
        else:
            path = Path(next(arg for arg in argv if arg.startswith("--export-filename=")).split("=", 1)[1])
        staged.append(path)
        data = _TRUNCATED_PDF if argv[0] == "cairosvg" and fast_fails else _PDF
        path.write_bytes(data)
        return _process(argv)

    result = export_pdf_with_fallback(svg, out, runner=runner)
    assert calls == engines
    assert result.engine == engines[-1]
    assert (result.fallback_reason is None) == (engines[-1] == "cairosvg")
    assert out.read_bytes() == _PDF
    assert all(not path.parent.exists() for path in staged)


def test_export_failed_native_does_not_clobber_output(tmp_path: Path) -> None:
    svg, out = tmp_path / "a.svg", tmp_path / "a.pdf"
    svg.write_text('<svg><path mask="url(#mask)"/></svg>')
    out.write_bytes(b"previous PDF")

    def runner(argv):
        assert argv[0] == "inkscape"
        return _process(argv, 1)

    with pytest.raises(RuntimeError, match="Native Inkscape"):
        export_pdf_with_fallback(svg, out, runner=runner)
    assert out.read_bytes() == b"previous PDF"


def test_export_rejects_a_destination_alias_of_its_source(tmp_path: Path) -> None:
    source, output = tmp_path / "drawing.svg", tmp_path / "DRAWING.SVG"
    source.write_text(f'<svg xmlns="{_SVG}"/>')
    if not output.exists():
        output.hardlink_to(source)
    original = source.read_bytes()
    with pytest.raises(ValueError):
        export_pdf_with_fallback(source, output, runner=lambda _: pytest.fail("Converter must not run."))
    assert source.read_bytes() == output.read_bytes() == original


def test_export_does_not_publish_truncated_native_pdf(tmp_path: Path) -> None:
    svg, out = tmp_path / "a.svg", tmp_path / "a.pdf"
    svg.write_text('<svg><path mask="url(#mask)"/></svg>')
    out.write_bytes(_PDF)

    def runner(argv):
        assert argv[0] == "inkscape"
        Path(next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--export-filename="))).write_bytes(_TRUNCATED_PDF)
        return _process(argv)

    with pytest.raises(RuntimeError, match="Native Inkscape"):
        export_pdf_with_fallback(svg, out, runner=runner)
    assert out.read_bytes() == _PDF


def test_fold_does_not_merge_overlapping_translucent_paths() -> None:
    path = '<path d="M0 0H10V10H0Z" opacity="0.5"/>'
    source = f'<svg xmlns="{_SVG}">{path}{path}</svg>'.encode()
    result = fold_svg_safe(source)
    assert result.svg_bytes == source and result.folded_count == 0


@pytest.mark.parametrize(("conversion_ok", "submit_ok", "discard"), [
    (True, True, False), (True, False, False), (True, False, True), (False, False, False),
])
def test_print_bridge_retains_staging_until_submission(
    tmp_path: Path, conversion_ok: bool, submit_ok: bool, discard: bool,
) -> None:
    path = tmp_path / "print job"
    path.write_bytes(b"%!PS-Adobe-3.0\n")
    calls = []
    staged = []

    def runner(argv):
        calls.append(argv[0])
        if argv[0] == "gs":
            assert "-dSAFER" in argv
            assert argv[-2:] == ["-f", str(path.resolve())]
            pdf = Path(next(arg for arg in argv if arg.startswith("-sOutputFile=")).split("=", 1)[1])
            staged.append(pdf.parent)
            pdf.write_bytes(_PDF if conversion_ok else _TRUNCATED_PDF)
            return _process(argv)
        assert argv[1:-1] == ["-P", "office-queue"]
        assert Path(argv[-1]).read_bytes().startswith(b"%PDF-")
        return _process(argv, 0 if submit_ok else 1)

    try:
        result = PrintBridge(runner=runner).submit(path, printer="office-queue", discard_on_failure=discard)
        assert calls == (["gs", "lpr"] if conversion_ok else ["gs"])
        assert result.stage == ("submit" if conversion_ok else "convert")
        assert result.submitted is submit_ok
        retained = not (submit_ok or discard)
        assert staged[0].exists() == retained
        assert result.staging_dir == (staged[0] if retained else None)
        assert path.exists()
    finally:
        for directory in staged:
            if directory.exists():
                rmtree(directory)


def test_print_pdf_skips_conversion_and_timeout_is_not_success(tmp_path: Path) -> None:
    path = tmp_path / "document.ps"
    path.write_bytes(_PDF)

    def runner(argv):
        assert argv == ["lpr", str(path.resolve())]
        return _process(argv, timed_out=True)

    result = PrintBridge(runner).submit(path)
    assert not result.submitted and result.reason == "process_timed_out"
    assert result.staging_dir is None and path.exists()
    with pytest.raises(ValueError, match="queue"):
        PrintBridge(runner).submit(path, printer="-r")


@pytest.mark.parametrize("invalid_pdf", [_TRUNCATED_PDF, _TRUNCATED_PDF + b"startxref\n9\n%%EOF\n"])
def test_print_rejects_a_truncated_direct_pdf_without_starting_cups(tmp_path: Path, invalid_pdf: bytes) -> None:
    path = tmp_path / "document.pdf"
    path.write_bytes(invalid_pdf)
    result = PrintBridge(lambda _: pytest.fail("CUPS must not receive an invalid PDF.")).submit(path)
    assert not result.submitted and result.stage == "inspect"
    assert path.read_bytes() == invalid_pdf
