"""Terminal http(s) links fetched into the preview cache (legacy fetch_web_link) against a fake HTTP server."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import http.server
import json
import os
from pathlib import Path
import threading
import time
from urllib.parse import urlencode

import pytest
from tornado.httpclient import AsyncHTTPClient, HTTPRequest
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig
from mpworkspace.ui_text import ui_text
from mpworkspace.web_links import (
    WEB_LINK_USER_AGENT,
    fetch_web_link,
    sweep_flat_cache,
    web_link_name,
    web_preview_verdict,
)

_PDF = b"%PDF-1.4\n" + b"0" * 4000 + b"\n%%EOF\n"


class _FakeSite:
    """Loopback HTTP server with scripted routes; records request headers per path."""

    def __init__(self) -> None:
        self.seen: dict[str, dict[str, str]] = {}
        site = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _send(self, code: int, body: bytes, ctype: str, extra: dict[str, str] | None = None,
                      length: int | None = None) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body) if length is None else length))
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802 - http.server API
                site.seen[self.path] = dict(self.headers)
                path = self.path
                if path == "/files/paper.pdf":
                    self._send(200, _PDF, "application/pdf")
                elif path == "/files/notes.txt":
                    self._send(200, b"plain notes\n", "text/plain; charset=utf-8")
                elif path == "/files/page.md":
                    self._send(200, b"<!DOCTYPE html><html><body>login</body></html>", "text/plain")
                elif path == "/files/README.md":
                    self._send(200, b"# readme", "text/html; charset=utf-8")
                elif path == "/files/fake.pdf":
                    self._send(200, b"not a pdf at all" * 10, "application/octet-stream")
                elif path == "/files/huge.bin":
                    self._send(200, b"x" * 10, "application/octet-stream", length=10)
                elif path == "/files/big.bin":
                    self._send(200, b"y" * 5000, "application/octet-stream")
                elif path == "/go/paper.pdf":
                    self._send(302, b"", "text/plain", {"Location": "/files/paper.pdf"})
                elif path == "/go/evil.pdf":
                    self._send(302, b"", "text/plain", {"Location": "file:///etc/passwd"})
                elif path == "/loop/a.pdf":
                    self._send(302, b"", "text/plain", {"Location": "/loop/a.pdf"})
                else:
                    self._send(404, b"missing", "text/plain")

            def log_message(self, *args: object) -> None:
                return None

        class Server(http.server.ThreadingHTTPServer):
            def handle_error(self, request, client_address) -> None:
                return None  # the fetcher hangs up early on purpose (size limits); keep output quiet

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


@contextmanager
def _site():
    site = _FakeSite()
    try:
        yield site
    finally:
        site.close()


def _leftovers(cache: Path) -> list[str]:
    folder = cache / "weblinks"
    return sorted(p.name for p in folder.iterdir() if p.name.startswith(".tmp-")) if folder.exists() else []


def test_previewable_files_are_fetched_with_legacy_naming_and_headers(tmp_path: Path) -> None:
    with _site() as site:
        result = fetch_web_link(site.base + "/files/paper.pdf", tmp_path)
        assert result["name"] == "paper.pdf"
        stored = Path(result["abs"])
        assert stored.parent == tmp_path / "weblinks" and stored.name.endswith("-paper.pdf")
        assert len(stored.name.split("-", 1)[0]) == 16
        assert stored.read_bytes() == _PDF
        headers = {k.lower(): v for k, v in site.seen["/files/paper.pdf"].items()}
        assert headers["user-agent"] == WEB_LINK_USER_AGENT and headers["accept"] == "*/*"
        assert "cookie" not in headers and "authorization" not in headers
        assert fetch_web_link(site.base + "/files/notes.txt", tmp_path)["name"] == "notes.txt"
        redirected = fetch_web_link(site.base + "/go/paper.pdf", tmp_path)
        assert Path(redirected["abs"]).read_bytes() == _PDF and redirected["name"] == "paper.pdf"
        assert Path(redirected["abs"]) != stored, "the cache key is the clicked URL, not the redirect target"
        assert _leftovers(tmp_path) == []


def test_content_not_matching_the_name_opens_externally(tmp_path: Path) -> None:
    with _site() as site:
        cases = {
            "/files/README.md": ui_text("term.web.is_page"),
            "/files/page.md": ui_text("term.web.is_page"),
            "/files/fake.pdf": ui_text("term.web.not_pdf"),
            "/files/absent.pdf": ui_text("term.web.http_error", code=404),
            "/go/evil.pdf": ui_text("term.web.unreachable"),
            "/loop/a.pdf": ui_text("term.web.unreachable"),
        }
        for path, detail in cases.items():
            assert fetch_web_link(site.base + path, tmp_path) == {"external": True, "detail": detail}, path
        assert not (tmp_path / "weblinks" / "passwd").exists()
        assert _leftovers(tmp_path) == []


def test_size_and_time_limits_and_no_partial_files(tmp_path: Path) -> None:
    with _site() as site:
        declared = fetch_web_link(site.base + "/files/huge.bin", tmp_path, max_bytes=5)
        assert declared == {"external": True, "detail": ui_text("term.web.too_large")}
        ticks = iter([0.0])  # the deadline is taken at start; every later reading is past it
        timed = fetch_web_link(site.base + "/files/big.bin", tmp_path, deadline_s=60,
                               clock=lambda: next(ticks, 999.0))
        assert timed == {"external": True, "detail": ui_text("term.web.timeout")}
        assert _leftovers(tmp_path) == []
        ok = fetch_web_link(site.base + "/files/big.bin", tmp_path, max_bytes=5000)
        assert Path(ok["abs"]).stat().st_size == 5000
        too_big = fetch_web_link(site.base + "/files/big.bin", tmp_path, max_bytes=4999)
        assert too_big == {"external": True, "detail": ui_text("term.web.too_large")}
        assert _leftovers(tmp_path) == []


def test_egress_guard_resolves_and_pins_every_hop(tmp_path: Path) -> None:
    with _site() as site:
        resolved: list[str] = []

        def resolver(host: str) -> list[str]:
            resolved.append(host)
            return ["127.0.0.1"]

        url = f"http://files.example.invalid:{site.port}/files/paper.pdf"
        result = fetch_web_link(url, tmp_path, resolver=resolver)
        assert Path(result["abs"]).read_bytes() == _PDF
        assert resolved == ["files.example.invalid"]
        host = {k.lower(): v for k, v in site.seen["/files/paper.pdf"].items()}["host"]
        assert host == f"files.example.invalid:{site.port}", "pinned dial keeps the original Host"
        # Negative control: the same loopback target is refused when private targets are disallowed.
        assert fetch_web_link(site.base + "/files/paper.pdf", tmp_path, allow_private=False) == {
            "external": True, "detail": ui_text("term.web.unreachable")}
        assert fetch_web_link(url, tmp_path, resolver=lambda _h: [], allow_private=True)["external"] is True
        # Red-team SSRF guards: workspace's own loopback ports and link-local metadata IPs are always blocked.
        assert fetch_web_link(site.base + "/files/paper.pdf", tmp_path, blocked_loopback_ports={site.port}) == {
            "external": True, "detail": ui_text("term.web.unreachable")}
        assert fetch_web_link(
            "http://meta.example.invalid/notes.txt", tmp_path, resolver=lambda _h: ["169.254.169.254"],
        ) == {"external": True, "detail": ui_text("term.web.unreachable")}
        # Public hop 0 redirecting to a private/loopback target must be blocked (cross-boundary SSRF).
        import httpx
        from mpworkspace import web_links as _wl

        seen_targets: list[str] = []

        class _FakeClient:
            def __init__(self, *args, **kwargs):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def stream(self, method, target_url, headers=None):
                seen_targets.append(target_url)
                is_first = target_url.startswith("https://public.example.invalid/")

                class _Resp:
                    status_code = 302 if is_first else 200
                    headers = ({"location": site.base + "/files/notes.txt"} if is_first
                               else {"content-type": "text/plain; charset=utf-8"})
                    def __enter__(self):
                        return self
                    def __exit__(self, *args):
                        return False
                    def iter_bytes(self, _chunk):
                        yield b"internal-secret"

                return _Resp()

        orig_client = httpx.Client
        orig_transport = _wl.create_pinned_transport
        httpx.Client = _FakeClient  # type: ignore[misc]
        _wl.create_pinned_transport = lambda decision: None  # type: ignore[assignment]
        try:
            ssrf = fetch_web_link(
                "https://public.example.invalid/notes.txt",
                tmp_path,
                resolver=lambda h: ["93.184.216.34"] if h == "public.example.invalid" else ["127.0.0.1"],
            )
            assert ssrf == {"external": True, "detail": ui_text("term.web.unreachable")}
            assert seen_targets == ["https://public.example.invalid/notes.txt"]
        finally:
            httpx.Client = orig_client
            _wl.create_pinned_transport = orig_transport


def test_links_that_are_not_http_file_links_are_refused() -> None:
    for bad in ("ftp://example.invalid/a.pdf", "http://user:pw@example.invalid/a.pdf", "http://example.invalid/",
                "javascript:alert(1)", "http://example.invalid/a%0Ab.pdf", ""):
        with pytest.raises(ValueError):
            web_link_name(bad)
    assert web_link_name("http://example.invalid/%ZZ") == "%ZZ", "legacy keeps undecodable escapes verbatim"
    long_name = "a" * 300 + ".pdf"
    trimmed = web_link_name("https://example.invalid/" + long_name)
    assert trimmed.endswith(".pdf") and len(trimmed.encode()) <= 180
    assert web_preview_verdict("x.png", "image/png", b"\x89PNG") is None
    assert web_preview_verdict("x.txt", "application/xhtml+xml", b"") == ui_text("term.web.is_page")


def test_flat_cache_sweep_evicts_lru_and_stale_temp_files(tmp_path: Path) -> None:
    folder = tmp_path / "weblinks"
    folder.mkdir()
    for index, name in enumerate(("old.pdf", "mid.pdf", "new.pdf")):
        path = folder / name
        path.write_bytes(b"z" * 100)
        os.utime(path, (1000 + index, 1000 + index))
    stale = folder / ".tmp-abc"
    stale.write_bytes(b"partial")
    os.utime(stale, (1, 1))
    fresh_tmp = folder / ".tmp-live"
    fresh_tmp.write_bytes(b"in flight")
    assert sweep_flat_cache(folder, 200, now=10_000) == 2
    assert sorted(p.name for p in folder.iterdir()) == [".tmp-live", "mid.pdf", "new.pdf"]


def test_term_file_route_fetches_web_links_and_previews_them(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()

    async def run() -> None:
        with _site() as site:
            sockets = bind_sockets(0, address="127.0.0.1")
            origin = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
            config = WorkspaceConfig(docs_root=tmp_path / "docs", state_dir=tmp_path / "state",
                                     cache_dir=tmp_path / "cache", allowed_origins={origin})
            app = create_workspace_app(config)
            server = HTTPServer(app)
            server.add_sockets(sockets)
            client = AsyncHTTPClient(force_instance=True)
            try:
                headers = {"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"}

                async def post(body: dict):
                    reply = await client.fetch(HTTPRequest(origin + "/api/term/file", method="POST", headers=headers,
                                                           body=json.dumps(body).encode()), raise_error=False)
                    return reply.code, json.loads(reply.body)

                code, found = await post({"url": site.base + "/files/paper.pdf"})
                assert code == 200 and found["name"] == "paper.pdf"
                preview = await client.fetch(origin + "/api/file?" + urlencode({"abs": found["abs"]}),
                                             headers={"Sec-Fetch-Site": "same-origin"}, raise_error=False)
                assert preview.code == 200 and preview.body == _PDF
                assert preview.headers["Content-Type"] == "application/pdf"
                assert await post({"url": site.base + "/files/README.md"}) == (
                    200, {"external": True, "detail": ui_text("term.web.is_page")})
                code, refused = await post({"url": "ftp://example.invalid/a.pdf"})
                assert code == 403 and refused["detail"]
            finally:
                client.close()
                server.stop()
                await asyncio.wait_for(server.close_all_connections(), 5)
                close_workspace_app(app)

    asyncio.run(run())
