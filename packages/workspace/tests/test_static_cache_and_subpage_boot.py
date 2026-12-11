"""Tests for StaticAssets caching, versioned importmap, subpage fast-path SSR, and WorkPool isolation."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time
from types import SimpleNamespace

import pytest
from tornado.httpclient import AsyncHTTPClient, HTTPRequest
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpworkspace import site_routes
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig
from mpworkspace.site_routes import LAZY_ASSET_NAMES, StaticAssets, stamp_index_html


def _make_config(tmp_path: Path, **kwargs) -> WorkspaceConfig:
    docs = tmp_path / "docs"
    docs.mkdir(exist_ok=True)
    return WorkspaceConfig(
        docs_root=docs,
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        **kwargs,
    )


@asynccontextmanager
async def _serve(app):
    sockets = bind_sockets(0, address="127.0.0.1")
    port = sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    server = HTTPServer(app)
    server.add_sockets(sockets)
    client = AsyncHTTPClient(force_instance=True)
    try:
        yield client, base
    finally:
        client.close()
        server.stop()
        await asyncio.wait_for(server.close_all_connections(), timeout=5.0)
        close_workspace_app(app)


def test_static_assets_etag_cache_304_invalidation_and_range(tmp_path: Path, monkeypatch) -> None:
    static = tmp_path / "static"
    static.mkdir()
    (static / "app.js").write_text("console.log('v1');", encoding="utf-8")
    (static / "data.txt").write_text("0123456789", encoding="utf-8")

    hash_calls = 0
    real_compute_etag = site_routes._compute_etag

    def _counting_etag(data: bytes) -> str:
        nonlocal hash_calls
        hash_calls += 1
        return real_compute_etag(data)

    monkeypatch.setattr(site_routes, "_compute_etag", _counting_etag)

    async def run() -> None:
        config = _make_config(tmp_path, static_dir=static)
        app = create_workspace_app(config)
        async with _serve(app) as (client, base):
            # First GET populates the cache and computes SHA-256 once.
            r1 = await client.fetch(base + "/static/app.js")
            assert r1.code == 200
            assert r1.body == b"console.log('v1');"
            etag1 = r1.headers["ETag"]
            assert etag1 and hash_calls == 1

            # Second GET hits the cache without recomputing ETag.
            r2 = await client.fetch(base + "/static/app.js")
            assert r2.code == 200
            assert r2.headers["ETag"] == etag1
            assert hash_calls == 1

            # Conditional GET with matching If-None-Match returns 304 without re-hashing.
            r3 = await client.fetch(
                HTTPRequest(base + "/static/app.js", headers={"If-None-Match": etag1}),
                raise_error=False,
            )
            assert r3.code == 304
            assert r3.headers["ETag"] == etag1
            assert hash_calls == 1

            # Editing the file invalidates the cached bytes and ETag.
            time.sleep(0.02)
            (static / "app.js").write_text("console.log('v2-updated');", encoding="utf-8")
            r4 = await client.fetch(
                HTTPRequest(base + "/static/app.js", headers={"If-None-Match": etag1}),
                raise_error=False,
            )
            assert r4.code == 200
            assert r4.body == b"console.log('v2-updated');"
            etag2 = r4.headers["ETag"]
            assert etag2 != etag1
            assert hash_calls == 2

            # Range requests continue to return 206 Partial Content and ignore If-None-Match.
            r_full = await client.fetch(base + "/static/data.txt")
            data_etag = r_full.headers["ETag"]
            r_range = await client.fetch(
                HTTPRequest(
                    base + "/static/data.txt",
                    headers={"Range": "bytes=3-6", "If-None-Match": data_etag},
                ),
                raise_error=False,
            )
            assert r_range.code == 206
            assert r_range.body == b"3456"
            assert r_range.headers["Content-Range"] == "bytes 3-6/10"

            # In-place directory replacement clears cache and serves new contents.
            shutil.rmtree(static)
            static.mkdir()
            (static / "app.js").write_text("console.log('v3-replaced');", encoding="utf-8")
            r5 = await client.fetch(base + "/static/app.js")
            assert r5.code == 200
            assert r5.body == b"console.log('v3-replaced');"
            assert r5.headers["ETag"] != etag2

    asyncio.run(run())


def test_static_assets_read_cached_does_not_hold_lock_during_disk_read(tmp_path: Path, monkeypatch) -> None:
    static = tmp_path / "static"
    static.mkdir()
    (static / "a.js").write_text("const a = 1;", encoding="utf-8")
    (static / "b.js").write_text("const b = 2;", encoding="utf-8")
    assets = StaticAssets(static)
    entered = threading.Event()
    release = threading.Event()
    real_stat_read = site_routes._stat_and_read_scoped

    def _slow_first(root_fd, rel_path, cached):
        if rel_path == "a.js":
            entered.set()
            assert release.wait(timeout=2.0), "concurrent read was blocked by lock"
        return real_stat_read(root_fd, rel_path, cached)

    monkeypatch.setattr(site_routes, "_stat_and_read_scoped", _slow_first)
    results: dict[str, bytes] = {}
    errors: list[BaseException] = []

    def _worker(name: str) -> None:
        try:
            data, _, _ = assets.read_cached(name)
            results[name] = data
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    try:
        t1 = threading.Thread(target=_worker, args=("a.js",))
        t1.start()
        assert entered.wait(timeout=2.0)
        # While t1 is inside disk I/O for a.js, reading b.js must complete without waiting for t1.
        data_b, ct_b, etag_b = assets.read_cached("b.js")
        assert data_b == b"const b = 2;"
        assert "javascript" in ct_b
        assert etag_b.startswith('"')
        release.set()
        t1.join(timeout=2.0)
        assert not t1.is_alive()
        assert not errors
        assert results["a.js"] == b"const a = 1;"
    finally:
        assets.close()


def test_stamp_index_html_importmap_lazy_assets_capabilities_and_subpage_modes() -> None:
    sample_html = (
        "<!doctype html><html><head>"
        '<link rel="stylesheet" href="/static/shared/tokens.css">\n'
        '<link rel="stylesheet" href="/static/vendor/dist/xterm.css">\n'
        '<link rel="stylesheet" href="/static/vendor/dist/terminal-fonts.css">\n'
        '<link rel="stylesheet" href="/static/app.css">\n'
        '<link rel="stylesheet" href="/static/preview/preview.css">\n'
        "</head><body>"
        '<script type="module" src="/static/entries/main-entry.js"></script>'
        "</body></html>"
    )
    stamps = {
        "index.html": 100,
        "shared/tokens.css": 101,
        "vendor/dist/xterm.css": 102,
        "vendor/dist/terminal-fonts.css": 127,
        "app.css": 103,
        "preview/preview.css": 104,
        "entries/main-entry.js": 105,
        "entries/detached-panel-entry.js": 106,
        "entries/detached-explainer-entry.js": 107,
        "entries/worker-entry.js": 108,
        "sw.js": 109,
        "shared/api.js": 110,
        "vendor/dist/pdf.mjs": 111,
        "vendor/dist/xterm.js": 112,
        "vendor/dist/addon-fit.js": 113,
        "vendor/dist/addon-unicode11.js": 114,
        "vendor/dist/addon-web-links.js": 115,
        "vendor/dist/markdown-it.min.js": 116,
        "vendor/dist/katex.min.js": 117,
        "vendor/dist/katex.min.css": 118,
        "vendor/dist/mathsplit.js": 119,
        "vendor/dist/mathsplit.min.js": 120,
        "vendor/dist/pdf_viewer.css": 121,
        "vendor/dist/unified-latex.min.js": 122,
        "control-panel/control-panel.css": 123,
        "translate/translate.css": 124,
        "explainer/explainer.css": 125,
        "voice/voice.css": 126,
    }

    # Verify expanded LAZY_ASSET_NAMES includes all required entries.
    for expected in (
        "mermaid.min.js",
        "pdf.mjs",
        "pdf.worker.mjs",
        "pdf_viewer.mjs",
        "addon-webgl.js",
        "xterm.js",
        "addon-fit.js",
        "addon-unicode11.js",
        "addon-web-links.js",
        "markdown-it.min.js",
        "katex.min.js",
        "katex.min.css",
        "mathsplit.js",
        "pdf_viewer.css",
        "unified-latex.min.js",
        "control-panel.css",
        "translate.css",
        "explainer.css",
        "voice.css",
    ):
        assert expected in LAZY_ASSET_NAMES

    # Default mode: valid importmap before module script, no capabilities when omitted, full CSS kept.
    default_out = stamp_index_html(sample_html, "ver123", stamps)
    match = re.search(r'<script type="importmap">(\{.*?\})</script>', default_out)
    assert match is not None
    importmap = json.loads(match.group(1))
    assert importmap["imports"]["/static/shared/api.js"] == "/static/shared/api.js?v=110"
    assert importmap["imports"]["/static/vendor/dist/pdf.mjs"] == "/static/vendor/dist/pdf.mjs?v=111"
    assert "/static/sw.js" not in importmap["imports"]
    assert "/static/entries/worker-entry.js" not in importmap["imports"]
    assert "/static/app.css" not in importmap["imports"]
    assert default_out.index('<script type="importmap">') < default_out.index('<script type="module"')
    assert "window.__CAPABILITIES__=" not in default_out
    assert "<body>" in default_out
    assert "/static/vendor/dist/xterm.css?v=102" in default_out
    assert "/static/vendor/dist/terminal-fonts.css?v=127" in default_out
    assert "/static/preview/preview.css?v=104" in default_out
    assert 'src="/static/entries/main-entry.js?v=105"' in default_out

    # Lazy URLs contain the expanded assets.
    urls_match = re.search(r"window\.__ASSET_URLS=(\{.*?\});", default_out)
    assert urls_match is not None
    lazy_urls = json.loads(urls_match.group(1))
    assert lazy_urls["xterm.js"] == "/static/vendor/dist/xterm.js?v=112"
    assert lazy_urls["control-panel.css"] == "/static/control-panel/control-panel.css?v=123"
    assert lazy_urls["explainer.css"] == "/static/explainer/explainer.css?v=125"
    assert lazy_urls["mathsplit.js"] == "/static/vendor/dist/mathsplit.js?v=119"
    assert lazy_urls["mathsplit.min.js"] == "/static/vendor/dist/mathsplit.min.js?v=120"

    # Capabilities injection + svc mode: body class, stripped xterm & preview CSS, swapped entry.
    caps = {"bundles": ["control-panel", "explainer"], "version": "1.2.3"}
    svc_out = stamp_index_html(sample_html, "ver123", stamps, capabilities=caps, page_mode="svc")
    assert 'window.__CAPABILITIES__={"bundles": ["control-panel", "explainer"], "version": "1.2.3"};' in svc_out
    assert '<body class="win ws-service-window">' in svc_out
    assert "xterm.css" not in svc_out
    assert "terminal-fonts.css" not in svc_out
    assert "preview.css" not in svc_out
    assert "/static/app.css?v=103" in svc_out
    assert 'src="/static/entries/detached-panel-entry.js?v=106"' in svc_out

    # code mode: body class, stripped xterm & preview CSS, swapped entry.
    code_out = stamp_index_html(sample_html, "ver123", stamps, capabilities=caps, page_mode="code")
    assert '<body class="win win-code ws-code-window">' in code_out
    assert "xterm.css" not in code_out
    assert "terminal-fonts.css" not in code_out
    assert "preview.css" not in code_out
    assert 'src="/static/entries/detached-panel-entry.js?v=106"' in code_out

    # explain mode: body class, stripped xterm CSS only, keeps preview.css, swapped explainer entry.
    explain_out = stamp_index_html(sample_html, "ver123", stamps, capabilities=caps, page_mode="explain")
    assert '<body class="win win-explain ws-explainer-window">' in explain_out
    assert "xterm.css" not in explain_out
    assert "terminal-fonts.css" not in explain_out
    assert "/static/preview/preview.css?v=104" in explain_out
    assert 'src="/static/entries/detached-explainer-entry.js?v=107"' in explain_out

    # pop mode: body class, stripped xterm CSS, keeps preview.css and main-entry.js.
    pop_out = stamp_index_html(sample_html, "ver123", stamps, capabilities=caps, page_mode="pop")
    assert '<body class="pop">' in pop_out
    assert "xterm.css" not in pop_out
    assert "terminal-fonts.css" not in pop_out
    assert "/static/preview/preview.css?v=104" in pop_out
    assert 'src="/static/entries/main-entry.js?v=105"' in pop_out

    # Fallback when dedicated entries are absent from stamps: keeps main-entry.js cleanly.
    stamps_no_dedicated = {
        k: v for k, v in stamps.items()
        if k not in ("entries/detached-panel-entry.js", "entries/detached-explainer-entry.js")
    }
    svc_fallback = stamp_index_html(sample_html, "ver123", stamps_no_dedicated, page_mode="svc")
    assert '<body class="win ws-service-window">' in svc_fallback
    assert 'src="/static/entries/main-entry.js?v=105"' in svc_fallback
    explain_fallback = stamp_index_html(sample_html, "ver123", stamps_no_dedicated, page_mode="explain")
    assert '<body class="win win-explain ws-explainer-window">' in explain_fallback
    assert 'src="/static/entries/main-entry.js?v=105"' in explain_fallback

    # No JS/MJS files -> omit importmap completely.
    css_only = stamp_index_html("<html><head></head><body></body></html>", "v0", {"app.css": 1})
    assert "importmap" not in css_only


def test_landing_handler_subpage_modes_and_capabilities(tmp_path: Path) -> None:
    static = tmp_path / "static"
    (static / "entries").mkdir(parents=True)
    (static / "vendor" / "dist").mkdir(parents=True)
    (static / "preview").mkdir(parents=True)
    (static / "shared").mkdir(parents=True)
    (static / "index.html").write_text(
        "<!doctype html><html><head>"
        '<link rel="stylesheet" href="/static/shared/tokens.css">\n'
        '<link rel="stylesheet" href="/static/vendor/dist/xterm.css">\n'
        '<link rel="stylesheet" href="/static/vendor/dist/terminal-fonts.css">\n'
        '<link rel="stylesheet" href="/static/app.css">\n'
        '<link rel="stylesheet" href="/static/preview/preview.css">\n'
        "</head><body>"
        '<script type="module" src="/static/entries/main-entry.js"></script>'
        "</body></html>",
        encoding="utf-8",
    )
    (static / "shared" / "tokens.css").write_text(":root{}", encoding="utf-8")
    (static / "vendor" / "dist" / "xterm.css").write_text(".xterm{}", encoding="utf-8")
    (static / "vendor" / "dist" / "terminal-fonts.css").write_text("@font-face{}", encoding="utf-8")
    (static / "app.css").write_text("body{}", encoding="utf-8")
    (static / "preview" / "preview.css").write_text(".pv{}", encoding="utf-8")
    (static / "entries" / "main-entry.js").write_text("export {};", encoding="utf-8")
    (static / "entries" / "detached-panel-entry.js").write_text("export {};", encoding="utf-8")
    (static / "entries" / "detached-explainer-entry.js").write_text("export {};", encoding="utf-8")

    fake_bundle = SimpleNamespace(name="explainer", routes=lambda _ctx: [], close=lambda: None)

    async def run() -> None:
        config = _make_config(tmp_path, static_dir=static)
        app = create_workspace_app(config, bundles=[fake_bundle])
        async with _serve(app) as (client, base):
            home = (await client.fetch(base + "/")).body.decode()
            assert "<body>" in home
            assert "/static/vendor/dist/xterm.css?v=" in home
            assert "/static/vendor/dist/terminal-fonts.css?v=" in home
            assert "/static/preview/preview.css?v=" in home
            assert "/static/entries/main-entry.js?v=" in home
            assert '<script type="importmap">' in home
            caps_match = re.search(r"window\.__CAPABILITIES__=(\{.*?\});", home)
            assert caps_match is not None
            from mpworkspace.ui_prefs import DEFAULT_UI_PREFS

            assert json.loads(caps_match.group(1)) == {
                "bundles": ["explainer"],
                "version": app.settings["workspace_version"],
                "ui_prefs": DEFAULT_UI_PREFS,
                "ui_prefs_rev": "default",
            }

            svc = (await client.fetch(base + "/?win=svc")).body.decode()
            assert '<body class="win ws-service-window">' in svc
            assert "xterm.css" not in svc and "terminal-fonts.css" not in svc and "preview.css" not in svc
            assert "/static/entries/detached-panel-entry.js?v=" in svc

            code = (await client.fetch(base + "/?win=code")).body.decode()
            assert '<body class="win win-code ws-code-window">' in code
            assert "xterm.css" not in code and "terminal-fonts.css" not in code and "preview.css" not in code
            assert "/static/entries/detached-panel-entry.js?v=" in code

            explain = (await client.fetch(base + "/?win=explain")).body.decode()
            assert '<body class="win win-explain ws-explainer-window">' in explain
            assert "xterm.css" not in explain and "terminal-fonts.css" not in explain and "/static/preview/preview.css?v=" in explain
            assert "/static/entries/detached-explainer-entry.js?v=" in explain

            pop = (await client.fetch(base + "/?pop=1")).body.decode()
            assert '<body class="pop">' in pop
            assert "xterm.css" not in pop and "terminal-fonts.css" not in pop and "/static/preview/preview.css?v=" in pop
            assert "/static/entries/main-entry.js?v=" in pop

    asyncio.run(run())


def test_workspace_bg_pool_is_isolated_and_closed_cleanly(tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    app = create_workspace_app(config)
    pool = app.settings["workspace_pool"]
    bg_pool = app.settings["workspace_bg_pool"]
    try:
        assert bg_pool is not pool
        assert pool._executor._max_workers == 8
        assert pool._capacity == 8 + 64
        assert bg_pool._executor._max_workers == 2
        assert bg_pool._capacity == 2 + 32
    finally:
        close_workspace_app(app)
    assert pool._closed is True
    assert bg_pool._closed is True
