"""Regression tests for the Wave 8 documents re-audit fixes (items 1-9)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from documents_testkit import FETCH, build_pdf, make_config, paper_pdf, serve_app
from mpcore.cache import ArtifactCache
from mpcore.process import ProcessResult
from mpdocuments import conversion, figvec, live_ops
from mpdocuments.bundle import DocumentsBundle, DocumentsSettings
from mpdocuments.conversion import DocumentConverter
from mpdocuments.figures import FigureCache
from mpdocuments.icloud import ICloudFetcher
from mpdocuments.live_ops import RawViewTokenStore, check_loopback_hook_request, extract_pdf_figboxes
from mpdocuments.paste import ClipboardImagePaster
from mpdocuments.preview import DocumentPreview
from mpworkspace.app import create_workspace_app

needs_qpdf = pytest.mark.skipif(shutil.which("qpdf") is None, reason="qpdf not installed")
_JSON = {**FETCH, "Content-Type": "application/json"}


def _pdf_with_large_image(image_bytes: int = 950_000) -> bytes:
    """Build a valid PDF containing a large uncompressed Image XObject (>900 KB) placed at a known rect."""
    # 950 KB grayscale image: 1000 x 950 x 1 byte
    img_w, img_h = 1000, max(1, image_bytes // 1000)
    raw_pixels = bytes([0xAB]) * (img_w * img_h)
    content = b"q 240 0 0 160 120 400 cm /Im1 Do Q\n"
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Resources << /XObject << /Im1 5 0 R >> >> /Contents 4 0 R >>",
        f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream",
        (f"<< /Type /XObject /Subtype /Image /Width {img_w} /Height {img_h} /ColorSpace /DeviceGray "
         f"/BitsPerComponent 8 /Length {len(raw_pixels)} >>\nstream\n").encode() + raw_pixels + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for idx, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{idx} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


@needs_qpdf
def test_figbox_handles_pdf_over_900kb_with_two_pass_qpdf_and_lru_cache(tmp_path: Path) -> None:
    pdf = tmp_path / "big_image.pdf"
    payload = _pdf_with_large_image(950_000)
    assert len(payload) > 900_000
    pdf.write_bytes(payload)
    first = extract_pdf_figboxes(tmp_path, "big_image.pdf")
    assert first["ok"] is True
    assert first["boxes"] == [{"page": 1, "left": 20.0, "top": 30.0, "width": 40.0, "height": 20.0}]
    # LRU cache hit returns an equal copy without mutating the cached value.
    first["boxes"][0]["page"] = 999
    second = extract_pdf_figboxes(tmp_path, "big_image.pdf")
    assert second["ok"] is True and second["boxes"][0]["page"] == 1


def test_figbox_route_catches_timeout_as_legacy_200_error(tmp_path: Path) -> None:
    config = make_config(tmp_path.resolve())
    (config.docs_root / "paper.pdf").write_bytes(paper_pdf(1))

    def boom(argv, *, cwd, timeout):
        raise TimeoutError("qpdf timed out")

    bundle = DocumentsBundle.from_workspace_config(config, runner=boom)

    async def run() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        async with serve_app(app) as (http, base):
            resp = await http.fetch(
                base + "/api/figbox/",
                method="POST",
                body=json.dumps({"path": "paper.pdf"}).encode(),
                headers=_JSON,
                raise_error=False,
            )
            assert resp.code == 200 and json.loads(resp.body) == {"ok": False, "why": "error", "boxes": []}

    asyncio.run(run())


def test_preview_converters_share_converter_and_stream_office_path(tmp_path: Path) -> None:
    config = make_config(tmp_path.resolve())
    doc = config.docs_root / "deck.docx"
    doc.write_bytes(b"docx bytes")
    pdf_bytes = b"%PDF-1.7\n1 0 obj<<>>endobj\n%%EOF\n"
    soffice_calls: list[list[str]] = []

    def runner(argv, *, cwd, timeout):
        soffice_calls.append(list(argv))
        out_dir = Path(argv[argv.index("--outdir") + 1])
        (out_dir / "input.pdf").write_bytes(pdf_bytes)
        return ProcessResult(argv=list(argv), returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=1.0)

    bundle = DocumentsBundle.from_workspace_config(config, runner=runner)
    bundle._settings = DocumentsSettings(soffice="/opt/soffice")
    try:
        converters = bundle.preview_converters(config)
        path_result, ctype = converters["office-pdf"](doc)
        assert isinstance(path_result, Path) and path_result.read_bytes() == pdf_bytes
        assert ctype == "application/pdf"
        # Calling preview.pdf_source reuses the same converter + cache (zero extra soffice invocations).
        _, _, _, preview = bundle.components(config)
        source = preview.pdf_source("deck.docx")
        assert (source.figure_cache.root / source.source).read_bytes() == pdf_bytes
        assert len(soffice_calls) == 1
    finally:
        bundle.close()


def test_mhtml_subprocess_preserves_pythonpath_for_homebrew_libexec(tmp_path: Path, monkeypatch) -> None:
    # Put a sentinel module ONLY on PYTHONPATH (nowhere in sys.path or CWD) and confirm -B -P imports it.
    extra_lib = tmp_path / "libexec"
    extra_lib.mkdir()
    (extra_lib / "mpdoc_sentinel_pkg.py").write_text("VALUE = 'from-pythonpath'\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(extra_lib))

    # 1. Verify _mhtml.py itself succeeds when dependencies live on PYTHONPATH under -B -P.
    archive = (
        'MIME-Version: 1.0\r\nContent-Type: multipart/related; boundary="B"\r\n\r\n'
        '--B\r\nContent-Type: text/html\r\nContent-Location: https://ex.invalid/a\r\n\r\n'
        '<html><body><p>ok</p></body></html>\r\n--B--\r\n'
    )
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.mhtml").write_text(archive, encoding="utf-8")
    seen_argv: list[list[str]] = []
    from mpcore.process import run_argv as real_run

    def spy_run(argv, *, cwd, timeout):
        seen_argv.append(list(argv))
        return real_run(argv, cwd=cwd, timeout=timeout)

    converter = DocumentConverter(docs, tmp_path / "cache", runner=spy_run)
    entry = converter.convert("a.mhtml", "mhtml_html")
    assert b"<p>ok</p>" in Path(entry.path).read_bytes()
    argv = seen_argv[0]
    assert "-I" not in argv and "-B" in argv and "-P" in argv
    pypath_arg = next(a for a in argv if a.startswith("PYTHONPATH="))
    assert str(extra_lib.resolve()) in pypath_arg or str(extra_lib) in pypath_arg

    # 2. Directly prove python -B -P with that PYTHONPATH imports the sentinel while ignoring CWD.
    poisoned_cwd = tmp_path / "poisoned_cwd"
    poisoned_cwd.mkdir()
    (poisoned_cwd / "mpdoc_sentinel_pkg.py").write_text("VALUE = 'from-cwd-bad'\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = pypath_arg.split("=", 1)[1]
    proc = subprocess.run(
        [sys.executable, "-B", "-P", "-c", "import mpdoc_sentinel_pkg; print(mpdoc_sentinel_pkg.VALUE)"],
        cwd=poisoned_cwd, env=env, capture_output=True, text=True, check=True,
    )
    assert proc.stdout.strip() == "from-pythonpath"


def test_nbconvert_sets_jupyter_path_and_versioned_cache_key(tmp_path: Path, monkeypatch) -> None:
    fake_pkg_parent = tmp_path / "libexec"
    share_jupyter = fake_pkg_parent / "share" / "jupyter"
    share_jupyter.mkdir(parents=True)
    fake_file = fake_pkg_parent / "mpdocuments" / "conversion.py"
    fake_file.parent.mkdir(parents=True)
    fake_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(conversion, "__file__", str(fake_file))
    conversion._nbconvert_version.cache_clear()
    monkeypatch.setattr(conversion, "_pkg_version", lambda name: "7.16.4")

    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "nb.ipynb").write_text('{"cells": []}', encoding="utf-8")
    seen: list[list[str]] = []

    def runner(argv, *, cwd, timeout):
        seen.append(list(argv))
        out = Path(argv[argv.index("--output-dir") + 1])
        (out / "document.html").write_bytes(b"<html>lab</html>")
        return ProcessResult(argv=list(argv), returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=1.0)

    converter = DocumentConverter(docs, tmp_path / "cache", runner=runner, nbconvert=["nbconvert-cli"], sandbox=False)
    entry1 = converter.convert("nb.ipynb", "notebook_html")
    assert any(a.startswith(f"JUPYTER_PATH={share_jupyter}") for a in seen[0])
    assert "nb-lab-7.16.4" in entry1.key
    conversion._nbconvert_version.cache_clear()
    monkeypatch.setattr(conversion, "_pkg_version", lambda name: "7.17.0")
    entry2 = converter.convert("nb.ipynb", "notebook_html")
    assert entry2.key != entry1.key and "nb-lab-7.17.0" in entry2.key
    conversion._nbconvert_version.cache_clear()


def test_furniture_cache_isolated_from_figures_eviction(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "paper.pdf").write_bytes(paper_pdf(2))
    cache_dir = tmp_path / "cache"
    figures = FigureCache(docs, cache_dir)
    figures.get_or_build("paper.pdf", "furniture", version=1, variant="furniture-v1-p2", producer=lambda _: b'{"box":[0,0,1,1]}')
    figures.get_or_build("paper.pdf", "pagesvg", version=1, variant="p1", producer=lambda _: b"X" * 2048)
    assert (cache_dir / "furniture" / "index.json").is_file()
    assert (cache_dir / "figures" / "index.json").is_file()
    # Aggressive sweep of figures (0 bytes) wipes pagesvg without evicting the furniture VLM result.
    assert ArtifactCache(cache_dir, "figures", max_bytes=0).sweep() == 1
    assert figures.lookup("paper.pdf", "pagesvg", 1, "p1") is None
    assert figures.lookup("paper.pdf", "furniture", 1, "furniture-v1-p2") is not None


def test_raw_asset_materializes_entry_before_opening_and_uses_public_port(tmp_path: Path) -> None:
    config = make_config(tmp_path.resolve(), public_port=9443)
    entry = config.docs_root / "cloud.html"
    entry.write_text("<html><head></head><body>ok</body></html>", encoding="utf-8")
    events: list[str] = []

    class TrackingFetcher(ICloudFetcher):
        def ensure_local(self, path, *, timeout: float = 45.0):
            events.append(f"materialize:{Path(path).name}")
            return None

    # Prove ensure_local is called BEFORE open_scoped_regular by making the file missing until ensure_local creates it.
    tokens = RawViewTokenStore(b"secret-key")
    st = entry.stat()
    tok = tokens.mint("cloud.html", st.st_mtime_ns)
    saved = entry.read_bytes()
    entry.unlink()

    def materialize_on_demand(path: Path) -> None:
        events.append(f"ensure:{path.name}")
        if not path.exists():
            path.write_bytes(saved)
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))

    data, ctype, is_entry = tokens.resolve_raw_asset(
        config.docs_root, tok, "cloud.html",
        converter=DocumentConverter(config.docs_root, config.cache_dir),
        ensure_local=materialize_on_demand,
    )
    assert is_entry is True and ctype == "text/html; charset=utf-8" and b"ok" in data
    assert events == ["ensure:cloud.html"]

    # frame-ancestors falls back to config.public_port when settings.frame_port is None.
    bundle = DocumentsBundle.from_workspace_config(config, raw_tokens=tokens, fetcher=TrackingFetcher(initializer=None))

    async def run() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        async with serve_app(app) as (http, base):
            resp = await http.fetch(f"{base}/api/raw/{tok}/cloud.html", raise_error=False)
            assert resp.code == 200
            csp = resp.headers["Content-Security-Policy"]
            assert "frame-ancestors 'self' http://127.0.0.1:9443 https://127.0.0.1:9443" in csp

    asyncio.run(run())


def test_loopback_hook_accepts_ipv4_mapped_ipv6_and_file_materializer_raw_reason(tmp_path: Path) -> None:
    assert check_loopback_hook_request("::ffff:127.0.0.1", {"Host": "127.0.0.1:8850"}) is True
    assert check_loopback_hook_request("::ffff:10.0.0.1", {"Host": "127.0.0.1:8850"}) is False

    target = tmp_path / "cloud.pdf"
    target.write_bytes(b"x")

    class FailingFetcher(ICloudFetcher):
        def dataless(self, path) -> bool:
            return True

    fetcher = FailingFetcher(fetch_fn=lambda p: (_ for _ in ()).throw(OSError("offline")), initializer=None)
    bundle = DocumentsBundle.from_workspace_config(make_config(tmp_path.resolve()), fetcher=fetcher)
    try:
        with pytest.raises(OSError) as caught:
            bundle.file_materializer(target)
        # Raw reason only (not pre-wrapped with "此文件位于 iCloud，未能下载：").
        assert str(caught.value) == "offline"
    finally:
        bundle.close()


def test_run_maintenance_keeps_existing_abs_scope_and_prunes_missing(tmp_path: Path) -> None:
    config = make_config(tmp_path.resolve())
    alive_abs = tmp_path / "alive_outside.pdf"
    alive_abs.write_bytes(b"x")
    gone_abs = tmp_path / "gone_outside.pdf"
    bundle = DocumentsBundle.from_workspace_config(config)
    try:
        bundle.cache.put_many([
            (f"abs:{alive_abs.resolve()}", "k1", "v1"),
            (f"abs:{gone_abs.resolve()}", "k2", "v2"),
        ])
        report = bundle.run_maintenance(config)
        assert report["translation_sources_removed"] == 1
        assert bundle.cache.get_many(f"abs:{alive_abs.resolve()}", ["k1"]) == {"k1": "v1"}
        assert bundle.cache.get_many(f"abs:{gone_abs.resolve()}", ["k2"]) == {}
    finally:
        bundle.close()


def test_paste_too_large_returns_json_413_and_prebuilt_helper_autodiscovery(tmp_path: Path) -> None:
    # Auto-discovery prefers prebuilt helper over swiftc compilation.
    prebuilt = tmp_path / "pbimage"
    prebuilt.write_text("#!/bin/sh\necho PARKED\necho RESTORED\n", encoding="utf-8")
    prebuilt.chmod(prebuilt.stat().st_mode | stat.S_IXUSR)
    paster = ClipboardImagePaster(
        tmp_path / "cache",
        runner=lambda *a, **k: pytest.fail("swiftc should not run when prebuilt exists"),
        prebuilt_candidates=(prebuilt,),
    )
    assert paster.helper_path() == prebuilt

    # Body > 20 MiB (20 MiB + 1024 bytes) reaches _PasteImageHandler and returns JSON 413.
    config = make_config(tmp_path.resolve())
    bundle = DocumentsBundle.from_workspace_config(config, terminal_writer=lambda _: None, paster=paster)
    oversize = b"\x00" * (20 * 1024 * 1024 + 1024)

    async def run() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        async with serve_app(app) as (http, base):
            resp = await http.fetch(
                base + "/api/paste/image/",
                method="POST",
                body=oversize,
                headers={**FETCH, "Content-Type": "image/png"},
                raise_error=False,
            )
            assert resp.code == 413 and json.loads(resp.body) == {"ok": False, "error": "too large"}

    asyncio.run(run())


def test_figvec_falls_back_to_pdfinfo_when_svg_lacks_pt_dimensions(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "p.pdf").write_bytes(build_pdf([[(72, 700, 12, "hi")]]))
    seen: list[list[str]] = []

    def runner(argv, *, cwd, timeout):
        seen.append(list(argv))
        if argv[0] == "pdftocairo":
            # SVG without pt units in width/height.
            Path(argv[-1]).write_text(
                '<svg xmlns="http://www.w3.org/2000/svg" width="612" height="792" viewBox="0 0 612 792">'
                '<path d="M 100 100 L 200 200 Z"/></svg>',
                encoding="utf-8",
            )
            return ProcessResult(argv=list(argv), returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=1.0)
        if argv[0] == "pdfinfo":
            return ProcessResult(argv=list(argv), returncode=0, stdout=b"Page    1 size: 612 x 792 pts (letter)\n",
                                 stderr=b"", timed_out=False, duration_ms=1.0)
        if argv[0] == "pdftoppm":
            Path(argv[-1] + ".pgm").write_bytes(b"P5\n10 10\n255\n" + bytes([0] * 100))
            return ProcessResult(argv=list(argv), returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=1.0)
        raise AssertionError(argv)

    figures = FigureCache(docs, tmp_path / "cache", runner=runner)
    res, hit = figvec.build_figvec(figures, "p.pdf", 1, 10.0, 10.0, 40.0, 30.0, runner=runner)
    assert res["ok"] is True and hit is False
    assert any(cmd[0] == "pdfinfo" for cmd in seen)


def test_preview_forwards_custom_runner_to_derived_figure_cache(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.docx").write_bytes(b"docx")
    pdf_bytes = b"%PDF-1.7\n1 0 obj<<>>endobj\n%%EOF\n"

    def custom_runner(argv, *, cwd, timeout):
        out = Path(argv[argv.index("--outdir") + 1])
        (out / "input.pdf").write_bytes(pdf_bytes)
        return ProcessResult(argv=list(argv), returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=1.0)

    converter = DocumentConverter(docs, tmp_path / "cache", runner=custom_runner, soffice="/opt/soffice", sandbox=False)
    figures = FigureCache(docs, tmp_path / "cache", runner=custom_runner)
    preview = DocumentPreview(docs, tmp_path / "cache", converter=converter, fetcher=ICloudFetcher(initializer=None),
                              figure_cache=figures)
    source = preview.pdf_source("a.docx")
    assert source.figure_cache._run is custom_runner


def test_routes_accept_trailing_slash(tmp_path: Path) -> None:
    config = make_config(tmp_path.resolve())
    bundle = DocumentsBundle.from_workspace_config(config)

    async def run() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        async with serve_app(app) as (http, base):
            sg = await http.fetch(base + "/api/tr/source-gen/?src=x.pdf", headers=FETCH, raise_error=False)
            assert sg.code == 200 and json.loads(sg.body) == {"src": "x.pdf", "generation": 0}
            tr = await http.fetch(base + "/api/tr/cache/", method="POST",
                                  body=json.dumps({"get": ["k"]}).encode(), headers=_JSON, raise_error=False)
            assert tr.code == 200 and json.loads(tr.body) == {"hits": {}}
            ex = await http.fetch(base + "/api/export/get/?t=missing", headers=FETCH, raise_error=False)
            assert ex.code == 404

    asyncio.run(run())
