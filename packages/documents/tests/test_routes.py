"""HTTP-level parity of the documents bundle routes against the legacy wire protocol (isolated loopback server)."""

from __future__ import annotations

import asyncio
import base64
import gzip
import io
import json
import shutil
import stat
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from documents_testkit import FETCH, make_config, paper_pdf, serve_app
from mpcore.process import ProcessResult
from mpdocuments.bundle import DocumentsBundle, DocumentsSettings
from mpdocuments.icloud import ICloudFetcher
from mpdocuments.live_ops import RAW_SANDBOX_CSP, RawViewTokenStore
from mpdocuments.paste import ClipboardImagePaster
from mpdocuments.translate_client import FURN_ASK_SYSTEM, FURN_SYSTEM, TranslateGatewayClient
from mpworkspace.app import create_workspace_app

needs_poppler = pytest.mark.skipif(shutil.which("pdftocairo") is None or shutil.which("pdftoppm") is None,
                                   reason="Poppler tools not installed")
_JSON = {**FETCH, "Content-Type": "application/json"}


async def _post(http, base: str, path: str, data: Any, headers: dict | None = None):
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    return await http.fetch(base + path, method="POST", body=body, headers=headers or _JSON, raise_error=False)


def _run(config, bundle, scenario) -> None:
    async def main() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        async with serve_app(app) as (http, base):
            await scenario(http, base)
    asyncio.run(main())


def test_view_and_raw_isolation_headers_helper_and_confinement(tmp_path: Path) -> None:
    config = make_config(tmp_path.resolve())
    docs = config.docs_root
    (docs / "page.html").write_text("<html><head><title>t</title></head><body>Hi</body></html>", encoding="utf-8")
    (docs / "page_files").mkdir()
    (docs / "page_files" / "style.css").write_text("body{}", encoding="utf-8")
    (docs / "page_files" / "font.woff2").write_bytes(b"wOF2")
    (docs / "other.css").write_text("x{}", encoding="utf-8")
    helper = tmp_path / "framehelper.js"
    helper.write_text("window.__helper=1;", encoding="utf-8")
    now = [1_700_000_000.0]
    tokens = RawViewTokenStore(b"unit-secret", ttl_s=60.0, clock=lambda: now[0])
    bundle = DocumentsBundle.from_workspace_config(config, raw_tokens=tokens)
    bundle._settings = DocumentsSettings(frame_helper=str(helper), frame_port=8850)

    async def scenario(http, base):
        view = await _post(http, base, "/api/view", {"path": "page.html"})
        assert view.code == 200, view.body
        data = json.loads(view.body)
        assert data["kind"] == "html" and set(data) == {"kind", "url", "ver", "meta"}
        assert view.headers["X-Doc-Ver"] == data["ver"] and view.headers["X-Doc-Meta"] == data["meta"]
        entry = await http.fetch(base + data["url"], raise_error=False)
        assert entry.code == 200
        csp = entry.headers["Content-Security-Policy"]
        assert csp.startswith(RAW_SANDBOX_CSP + "; frame-ancestors 'self' http://127.0.0.1:8850 https://127.0.0.1:8850")
        assert "allow-same-origin" not in csp and entry.headers["Cache-Control"] == "no-store"
        assert b"<script>window.__helper=1;</script></head>" in entry.body
        head = await http.fetch(base + data["url"], method="HEAD", raise_error=False)
        assert (head.code, head.body, head.headers["Content-Length"]) == (200, b"", str(len(entry.body)))
        assert head.headers["Content-Security-Policy"] == csp
        token = data["url"].split("/")[3]
        css = await http.fetch(f"{base}/api/raw/{token}/page_files/style.css", raise_error=False)
        assert css.code == 200 and css.headers["Access-Control-Allow-Origin"] == "null"
        assert css.headers["Content-Security-Policy"] == RAW_SANDBOX_CSP
        font = await http.fetch(f"{base}/api/raw/{token}/page_files/font.woff2", raise_error=False)
        assert font.headers["Access-Control-Allow-Origin"] == "null"
        for bad in (f"/api/raw/{token}/other.css", f"/api/raw/{token}X/page.html"):
            assert (await http.fetch(base + bad, raise_error=False)).code == 403
        # Untrusted Host header must never be interpolated into frame-ancestors CSP.
        forged_host = await http.fetch(base + data["url"], headers={"Host": "evil.attacker:8850"}, raise_error=False)
        assert forged_host.code == 200
        assert "evil.attacker" not in forged_host.headers["Content-Security-Policy"]
        assert forged_host.headers["Content-Security-Policy"] == RAW_SANDBOX_CSP + "; frame-ancestors 'self'"
        assert (await _post(http, base, "/api/view", {"path": "missing.html"})).code == 400
        now[0] += 120
        assert (await http.fetch(base + data["url"], raise_error=False)).code == 403

    _run(config, bundle, scenario)


def test_view_reports_icloud_failure_as_502(tmp_path: Path) -> None:
    config = make_config(tmp_path.resolve())
    (config.docs_root / "cloud.html").write_text("<html></html>", encoding="utf-8")

    class Offline(ICloudFetcher):
        def ensure_local(self, path, *, timeout: float = 45.0):
            return "This file is in iCloud and could not be downloaded: offline\n"

    bundle = DocumentsBundle.from_workspace_config(config, fetcher=Offline(initializer=None))

    async def scenario(http, base):
        resp = await _post(http, base, "/api/view", {"path": "cloud.html"})
        assert resp.code == 502 and json.loads(resp.body)["error"] == "icloud"

    _run(config, bundle, scenario)


@needs_poppler
def test_pagesvg_figvec_figbox_and_version_pinning(tmp_path: Path) -> None:
    config = make_config(tmp_path.resolve())
    pdf = config.docs_root / "paper.pdf"
    pdf.write_bytes(paper_pdf(3))
    st = pdf.stat()
    ver = f"{st.st_mtime_ns}-{st.st_size}"
    bundle = DocumentsBundle.from_workspace_config(config)

    async def scenario(http, base):
        page = await http.fetch(f"{base}/api/pagesvg?path=paper.pdf&page=1&ver={ver}", headers=FETCH,
                                raise_error=False, decompress_response=False)
        assert page.code == 200 and page.headers["Content-Encoding"] == "gzip"
        assert page.headers["Cache-Control"] == "private, max-age=600"
        assert page.headers["X-Pagesvg-Cache"] == "miss" and b"<svg" in gzip.decompress(page.body)[:400]
        again = await http.fetch(f"{base}/api/pagesvg?path=paper.pdf&page=1", headers=FETCH, raise_error=False)
        assert again.headers["X-Pagesvg-Cache"] == "hit" and again.headers["Cache-Control"] == "no-store"
        stale = await http.fetch(f"{base}/api/pagesvg?path=paper.pdf&page=1&ver=1-1", headers=FETCH,
                                 raise_error=False)
        assert stale.code == 409 and json.loads(stale.body) == {"error": "changed"}
        assert (await http.fetch(f"{base}/api/pagesvg?path=paper.pdf&page=99", headers=FETCH,
                                 raise_error=False)).code == 404
        bad = await http.fetch(f"{base}/api/pagesvg?path=nope.pdf&page=1", headers=FETCH, raise_error=False)
        assert bad.code == 400 and json.loads(bad.body) == {"error": "bad_request", "detail": "path"}

        empty = await _post(http, base, "/api/figvec",
                            {"path": "paper.pdf", "page": 1, "box": {"left": 60, "top": 82, "width": 10, "height": 5}})
        assert empty.code == 204 and empty.headers["X-Figvec-Why"] == "empty"
        vec = await _post(http, base, "/api/figvec",
                          {"path": "paper.pdf", "page": 1, "box": {"left": 10, "top": 15, "width": 80, "height": 30}})
        assert vec.code == 200 and vec.headers["Content-Type"].startswith("image/svg+xml")
        assert (await _post(http, base, "/api/figvec", {"reject": "too small", "page": 0})).code == 204
        box_err = await _post(http, base, "/api/figvec", {"path": "paper.pdf", "page": "x", "box": {}})
        assert box_err.code == 400 and json.loads(box_err.body)["detail"] == "box"

        boxes = await _post(http, base, "/api/figbox", {"path": "paper.pdf"})
        assert boxes.code == 200 and json.loads(boxes.body) == {"ok": True, "boxes": []}

        # Terminal-opened absolute PDFs resolve through the core file service policy (same-page only).
        outside = tmp_path / "outside.pdf"
        outside.write_bytes(paper_pdf(1))
        from urllib.parse import quote
        absolute = await http.fetch(f"{base}/api/pagesvg?abs={quote(str(outside.resolve()))}&page=1", headers=FETCH,
                                    raise_error=False)
        assert absolute.code == 200 and absolute.headers["X-Pagesvg-Cache"] == "miss"
        refused = await http.fetch(f"{base}/api/pagesvg?abs={quote(str(outside.resolve()))}&page=1",
                                   headers={"Sec-Fetch-Site": "same-site"}, raise_error=False)
        assert refused.code in (400, 403)

    _run(config, bundle, scenario)


@needs_poppler
def test_furniture_route_uses_gateway_probes_and_caches(tmp_path: Path) -> None:
    config = make_config(tmp_path.resolve())
    (config.docs_root / "paper.pdf").write_bytes(paper_pdf(4, stamp_page=None, wide_figure_page=None))
    calls: list[str] = []

    def gateway(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body["system"])
        text = ('{"body":{"left":100,"top":120,"right":950,"bottom":920}}' if body["system"] == FURN_SYSTEM
                else '{"verdict":"content"}')
        return httpx.Response(200, json={"content": [{"type": "text", "text": text}]})

    client = TranslateGatewayClient(transport=httpx.MockTransport(gateway))
    bundle = DocumentsBundle.from_workspace_config(config, translate_client=client)

    async def scenario(http, base):
        assert (await _post(http, base, "/api/furniture?path=paper.pdf&pages=4", {})).code == 405
        first = await http.fetch(f"{base}/api/furniture?path=paper.pdf&pages=4", headers=FETCH, raise_error=False)
        assert first.code == 200 and first.headers["X-Furniture-Cache"] == "miss"
        result = json.loads(first.body)
        assert result["why"] == "ok" and result["repeat"] >= 2 and result["pages"] == 4
        assert result["box"][1] > 0.06 and result["box"][1] + result["box"][3] < 0.93
        assert calls.count(FURN_SYSTEM) == 2 and FURN_ASK_SYSTEM not in calls
        second = await http.fetch(f"{base}/api/furniture?path=paper.pdf&pages=4", headers=FETCH, raise_error=False)
        assert second.headers["X-Furniture-Cache"] == "hit" and calls.count(FURN_SYSTEM) == 2
        bad = await http.fetch(f"{base}/api/furniture?path=paper.pdf&pages=401", headers=FETCH, raise_error=False)
        assert bad.code == 400 and json.loads(bad.body)["detail"] == "range"

    _run(config, bundle, scenario)


def test_texbuild_route_returns_legacy_shape(tmp_path: Path) -> None:
    config = make_config(tmp_path.resolve())
    (config.docs_root / "main.tex").write_text("\\documentclass{article}", encoding="utf-8")
    bundle = DocumentsBundle.from_workspace_config(config)
    bundle._settings = DocumentsSettings(latexmk=str(tmp_path / "no-latexmk"))

    async def scenario(http, base):
        resp = await _post(http, base, "/api/texbuild", {"path": "main.tex", "calls": ["cref:a"]})
        data = json.loads(resp.body)
        assert resp.code == 200 and data["ok"] is False and data["why"] == "no-latexmk"
        assert {"engine", "rc", "errors", "citestyle", "ms"} <= set(data)
        bad = await _post(http, base, "/api/texbuild", {"path": "../etc/x.tex"})
        assert bad.code == 400 and json.loads(bad.body) == {"error": "bad_request", "detail": "path"}

    _run(config, bundle, scenario)


def test_export_zip_legacy_entry_rules_and_one_time_download(tmp_path: Path) -> None:
    config = make_config(tmp_path.resolve())
    bundle = DocumentsBundle.from_workspace_config(config)

    async def scenario(http, base):
        files = [{"path": "paper.md", "text": "# 标题"}, {"path": "assets/fig.png", "b64": base64.b64encode(b"png").decode()},
                 {"path": "skipped.txt"}, "not a dict"]
        resp = await _post(http, base, "/api/export/zip", {"files": files, "name": "论文 译文"})
        data = json.loads(resp.body)
        assert resp.code == 200 and data["ok"] is True and data["url"].startswith("/api/export/get?t=")
        got = await http.fetch(base + data["url"], headers=FETCH, raise_error=False)
        assert got.code == 200 and got.headers["Content-Type"] == "application/zip"
        assert got.headers["Content-Length"] == str(len(got.body))
        assert "filename*=UTF-8''%E8%AE%BA%E6%96%87%20%E8%AF%91%E6%96%87.zip" in got.headers["Content-Disposition"]
        with zipfile.ZipFile(io.BytesIO(got.body)) as archive:
            assert sorted(archive.namelist()) == ["assets/fig.png", "paper.md"]
        expired = await http.fetch(base + data["url"], headers=FETCH, raise_error=False)
        assert expired.code == 404 and expired.body.decode() == "导出已过期，请重新导出\n"
        traversal = await _post(http, base, "/api/export/zip", {"files": [{"path": "../x", "text": "y"}]})
        assert traversal.code == 400 and json.loads(traversal.body)["detail"].startswith("bad path:")
        nothing = await _post(http, base, "/api/export/zip", {"files": [{"path": "a.md"}]})
        assert nothing.code == 400 and json.loads(nothing.body)["detail"] == "no usable files"

    _run(config, bundle, scenario)


def _fake_helper(tmp_path: Path, events: list[str]) -> Path:
    script = tmp_path / "pbimage-fake"
    script.write_text("#!/bin/sh\n" + "".join(f"echo {event}\n" for event in events), encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def test_paste_image_parks_then_sends_ctrl_v_and_reports_event(tmp_path: Path) -> None:
    config = make_config(tmp_path.resolve())
    written: list[str] = []
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    helper = _fake_helper(tmp_path, ["PARKED", "READ", "RESTORED"])
    bundle = DocumentsBundle.from_workspace_config(
        config, terminal_writer=written.append, paster=ClipboardImagePaster(config.cache_dir, helper=helper))

    async def scenario(http, base):
        headers = {**FETCH, "Content-Type": "image/png"}
        resp = await _post(http, base, "/api/paste/image", png, headers)
        assert resp.code == 200, resp.body
        assert json.loads(resp.body) == {"ok": True, "event": "RESTORED", "detail": "图片已送达"}
        assert written == ["\x16"]
        empty = await http.fetch(base + "/api/paste/image", method="POST", body=b"", headers=headers,
                                 raise_error=False)
        assert empty.code == 400 and json.loads(empty.body) == {"ok": False, "error": "empty"}
        assert list(config.cache_dir.glob("*.png")) == []

    _run(config, bundle, scenario)


def test_paste_image_timeout_no_terminal_and_failed_park(tmp_path: Path) -> None:
    config = make_config(tmp_path.resolve())
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    timeout_helper = _fake_helper(tmp_path, ["PARKED", "TIMEOUT"])
    written: list[str] = []
    bundle = DocumentsBundle.from_workspace_config(
        config, terminal_writer=written.append, paster=ClipboardImagePaster(config.cache_dir, helper=timeout_helper))
    headers = {**FETCH, "Content-Type": "image/png"}

    async def scenario(http, base):
        resp = await _post(http, base, "/api/paste/image", png, headers)
        assert json.loads(resp.body) == {"ok": False, "event": "TIMEOUT",
                                         "detail": "Claude 未读取图片：终端可能不处于输入状态"}

    _run(config, bundle, scenario)

    (tmp_path / "broken").mkdir()
    broken_helper = _fake_helper(tmp_path / "broken", ["NOPE"])
    broken = DocumentsBundle.from_workspace_config(
        config, terminal_writer=written.append, paster=ClipboardImagePaster(config.cache_dir, helper=broken_helper))

    async def failing(http, base):
        resp = await _post(http, base, "/api/paste/image", png, headers)
        assert resp.code == 500 and json.loads(resp.body) == {"ok": False, "error": "pbimage 未能写入剪贴板：NOPE"}

    _run(config, broken, failing)

    no_term = DocumentsBundle.from_workspace_config(config)

    async def detached(http, base):
        resp = await _post(http, base, "/api/paste/image", png, headers)
        assert resp.code == 409 and json.loads(resp.body) == {"ok": False, "error": "终端未连接，请先打开终端"}

    _run(config, no_term, detached)


def test_paste_helper_compiles_packaged_source_once(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def swiftc(argv, *, cwd, timeout):
        calls.append(list(argv))
        out = Path(argv[argv.index("-o") + 1])
        out.write_text("#!/bin/sh\necho PARKED\n", encoding="utf-8")
        out.chmod(0o755)
        return ProcessResult(argv=list(argv), returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=1.0)

    paster = ClipboardImagePaster(tmp_path / "cache", runner=swiftc)
    first = paster.helper_path()
    assert paster.helper_path() == first and len(calls) == 1
    assert calls[0][:2] == ["swiftc", "-O"] and first.name.startswith("pbimage-")
    source = Path(calls[0][2]).name
    assert source == "pbimage.swift"


def test_icloud_hook_gate_and_materialization(tmp_path: Path) -> None:
    config = make_config(tmp_path.resolve())
    target = config.docs_root / "notes.md"
    target.write_text("x", encoding="utf-8")

    class Fetcher(ICloudFetcher):
        def __init__(self) -> None:
            super().__init__(initializer=None)
            self.seen: list[str] = []

        def dataless(self, path) -> bool:
            return str(path).endswith("notes.md") and not self.seen

        def materialize_file(self, path, *, max_bytes=0, timeout=0.0):
            self.seen.append(path)
            return {"ok": False, "downloaded": 0, "bytes": 0, "seconds": 0.0, "skipped_reason": "error",
                    "error": "offline", "files": []}

    fetcher = Fetcher()
    bundle = DocumentsBundle.from_workspace_config(config, fetcher=fetcher, icloud_roots=[config.docs_root])
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": str(target)}}

    async def scenario(http, base):
        resp = await http.fetch(base + "/api/icloud/hook", method="POST", body=json.dumps(payload).encode(),
                                raise_error=False)
        data = json.loads(resp.body)
        assert resp.code == 200 and data["hookSpecificOutput"]["additionalContext"] == "注意：自动从 iCloud 拉取 `notes.md` 失败：offline"
        assert fetcher.seen == [str(target)]
        get = await http.fetch(base + "/api/icloud/hook", raise_error=False)
        assert get.code == 405
        oversized = await http.fetch(base + "/api/icloud/hook", method="POST", body=b" " * (256 * 1024 + 1),
                                     raise_error=False)
        assert oversized.code == 413
        for header in ({"Origin": "https://evil.example"}, {"Sec-Fetch-Site": "cross-site"},
                       {"X-Forwarded-For": "1.2.3.4"}, {"Tailscale-User-Login": "someone"}):
            gated = await http.fetch(base + "/api/icloud/hook", method="POST", body=b"{}", headers=header,
                                     raise_error=False)
            assert gated.code == 403 and json.loads(gated.body) == {"ok": False, "error": "host_gate_closed"}
        noop = await http.fetch(base + "/api/icloud/hook", method="POST", body=b"not json", raise_error=False)
        assert noop.code == 200 and json.loads(noop.body) == {}

    _run(config, bundle, scenario)


def test_bundle_settings_contract_and_file_service_hooks(tmp_path: Path) -> None:
    config = make_config(tmp_path.resolve(), bundle_settings={"documents": {
        "translate_model": "translate-alt", "translation_cache_max_mb": 50, "icloud_hook_roots": ["~/Desktop"],
    }})
    bundle = DocumentsBundle.from_workspace_config(config)
    try:
        assert bundle.translate_client._model == "translate-alt"
        converters = bundle.preview_converters(config)
        assert set(converters) == {"office-pdf", ".epub"}
        with pytest.raises(Exception):
            DocumentsBundle.from_workspace_config(make_config(tmp_path.resolve(), bundle_settings={
                "documents": {"unknown_key": 1}}))
        jobs = bundle.background_jobs(config)
        assert [job.name for job in jobs] == ["documents-icloud-selfcheck", "documents-maintenance"]
        assert bundle.run_maintenance(config) == {"translation_sources_removed": 0, "vacuumed": 0,
                                                  "texbuild_removed": 0}
    finally:
        bundle.close()


def test_pagesvg_and_figvec_emit_sandbox_csp(tmp_path: Path) -> None:
    """SVG responses on /api/pagesvg and /api/figvec must carry sandbox CSP and nosniff."""
    root = tmp_path.resolve()
    config = make_config(root)
    (config.docs_root / "paper.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
    sample_svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="100pt" height="100pt" viewBox="0 0 100 100"><path d="M0 0L50 50"/></svg>'

    def fake_runner(argv, *, cwd, timeout):
        if argv[0] == "pdftocairo":
            Path(argv[-1]).write_bytes(sample_svg)
        elif argv[0] == "pdftoppm":
            Path(argv[-1] + ".pgm").write_bytes(b"P5\n10 10\n255\n" + b"\x00" * 100)
        return ProcessResult(argv=list(argv), returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=1.0)

    bundle = DocumentsBundle.from_workspace_config(config, runner=fake_runner)

    async def scenario(http, base):
        page_resp = await http.fetch(base + "/api/pagesvg?path=paper.pdf&page=1", headers=FETCH, raise_error=False)
        assert page_resp.code == 200
        assert "sandbox" in page_resp.headers.get("Content-Security-Policy", "")
        assert "default-src 'none'" in page_resp.headers.get("Content-Security-Policy", "")
        assert page_resp.headers.get("X-Content-Type-Options") == "nosniff"

        vec_resp = await _post(http, base, "/api/figvec", {
            "path": "paper.pdf", "page": 1, "box": {"left": 0, "top": 0, "width": 50, "height": 50},
        })
        assert vec_resp.code == 200
        assert "sandbox" in vec_resp.headers.get("Content-Security-Policy", "")
        assert "default-src 'none'" in vec_resp.headers.get("Content-Security-Policy", "")
        assert vec_resp.headers.get("X-Content-Type-Options") == "nosniff"

    _run(config, bundle, scenario)
