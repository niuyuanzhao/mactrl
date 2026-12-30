"""Wave 8 sub-port proxy parity: name-selected injections, a2a session, code layer, frame-ancestors."""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import gzip
import json
import logging
import os
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any

import pytest
from tornado import routing, web, websocket
from tornado.httpclient import AsyncHTTPClient, HTTPRequest
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
from tornado.websocket import websocket_connect

from mpcore.credentials import CredentialBroker
from mpworkspace.auth import SessionAuth
from mpworkspace.config import WorkspaceConfig, hash_password
from mpworkspace.proxy import (
    CodeOwnerService,
    SubPortProxySpec,
    SubPortSettings,
    close_subport_proxy_app,
    create_subport_proxy_app,
    default_subport_specs,
    frame_ancestors_policy,
    load_subport_settings,
    migrate_legacy_owner_file,
    missing_secret_warnings,
    owner_query,
    start_subport_proxies,
)
from mpworkspace.proxy import assets, handlers, inject
from mpworkspace.proxy.admin_session import AISTUDIO_ADMIN, GEMINI_WEB_ADMIN, WebAdminProfile, needs_relogin
from mpworkspace.proxy.gate import _host_allowed, login_redirect_url, trusted_origins

_ORIGIN = "https://workspace.example.invalid:8850"
_TIMEOUT = 5.0
_IFRAME_NAV = {"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"}
_SUBRESOURCE = {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}
_CPA_KEY = "cpa-management-test-key"
_BIFROST_TOKEN = "bifrost-setup-test-token"
_ADMIN_PASSWORD = "fake-admin-password"
_HTML = b"<!doctype html><html><head><title>svc</title></head><body><p>panel</p></body></html>"
_JS = b"console.log('asset');\n"
_WORKBENCH = (
    b'<!doctype html><html><head><meta id="vscode-workbench-web-configuration" data-settings="{}"></head>'
    b'<body><script type="module" src="./static/out/vs/code/browser/workbench/workbench.js"></script>'
    b"</body></html>"
)


# --- fixtures ---------------------------------------------------------------------------------


def _secret_file(tmp_path: Path, name: str, text: str, mode: int = 0o600) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    os.chmod(path, mode)
    return path


def _dotenv_ref(path: Path, name: str, key: str) -> dict[str, Any]:
    return {"name": name, "source": "dotenv_key", "location": str(path), "key": key,
            "require_mode_0600": True, "cache_by_mtime": True}


def _config(tmp_path: Path, proxies: dict[str, Any] | None = None, origins: set[str] | None = None) -> WorkspaceConfig:
    docs = tmp_path / "docs"
    docs.mkdir(exist_ok=True)
    return WorkspaceConfig(
        docs_root=docs,
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        allowed_origins=origins if origins is not None else {_ORIGIN},
        require_password=True,
        cookie_secret="p" * 64,
        bundle_settings={"control-panel": {"proxies": proxies or {}}},
    )


def _cookie(config: WorkspaceConfig) -> str:
    return f"{SessionAuth.cookie_name}={SessionAuth(config).issue_cookie_value()}"


class _IsUpgrade(routing.Matcher):
    def match(self, request: Any) -> dict[str, Any] | None:
        if (request.headers.get("Upgrade") or "").lower() == "websocket":
            return {}
        return None


class _Upstream:
    """Recording fake upstream for Bifrost/CPA/code-server-shaped responses."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.ws: list[dict[str, Any]] = []

    def last(self, path: str) -> dict[str, Any]:
        return [r for r in self.requests if r["path"] == path][-1]

    def app(self) -> web.Application:
        rec = self

        class Http(web.RequestHandler):
            def compute_etag(self) -> None:
                return None

            async def get(self, _path: str) -> None:
                req = self.request
                rec.requests.append({"method": req.method, "path": req.path, "query": req.query,
                                     "headers": {k.lower(): v for k, v in req.headers.get_all()}})
                path = req.path
                self.set_header("X-Frame-Options", "DENY")
                self.set_header("Content-Security-Policy", "frame-ancestors 'none'")
                self.set_header("ETag", '"v1"')
                self.set_header("Cache-Control", "max-age=600")
                if path == "/workbench":
                    self.set_header("Content-Type", "text/html; charset=utf-8")
                    self.write(_WORKBENCH)
                elif path.endswith(".html") or path == "/":
                    if "missing" in path:
                        self.set_status(404)
                    self.set_header("Content-Type", "text/html; charset=utf-8")
                    self.write(_HTML)
                elif path.endswith(".js"):
                    self.set_header("Content-Type", "application/javascript")
                    self.write(_JS)
                else:
                    self.set_header("Content-Type", "application/json")
                    self.write(b'{"ok":true}')

            post = get

        class Ws(websocket.WebSocketHandler):
            def check_origin(self, origin: str) -> bool:
                return True

            def open(self, *_args: Any) -> None:
                rec.ws.append({"path": self.request.path, "query": self.request.query,
                               "headers": {k.lower(): v for k, v in self.request.headers.get_all()}})

            async def on_message(self, message: str | bytes) -> None:
                await self.write_message(f"echo:{message}")

        return web.Application([routing.Rule(_IsUpgrade(), Ws), (r"/(.*)", Http)])


@asynccontextmanager
async def _serve(app: web.Application, closer: Any = None):
    sockets = bind_sockets(0, address="127.0.0.1")
    server = HTTPServer(app)
    server.add_sockets(sockets)
    port = sockets[0].getsockname()[1]
    client = AsyncHTTPClient(force_instance=True)
    try:
        yield client, f"http://127.0.0.1:{port}", f"ws://127.0.0.1:{port}"
    finally:
        server.stop()
        try:
            await asyncio.wait_for(server.close_all_connections(), _TIMEOUT)
        finally:
            client.close()
            if closer is not None:
                await closer(app)


@asynccontextmanager
async def _proxy_stack(config: WorkspaceConfig, name: str, upstream_app: web.Application, **kwargs: Any):
    async with _serve(upstream_app) as (_, up_base, _):
        spec = next(spec for spec in default_subport_specs({name: up_base}) if spec.name == name)
        app = create_subport_proxy_app(config, spec, main_origin=_ORIGIN, auth=SessionAuth(config), **kwargs)
        async with _serve(app, closer=close_subport_proxy_app) as (client, base, ws_base):
            yield client, base, ws_base, app


async def _get(client: AsyncHTTPClient, url: str, cookie: str, headers: dict[str, str] | None = None, **kw: Any):
    return await client.fetch(url, headers={**(headers or _SUBRESOURCE), "Cookie": cookie}, raise_error=False, **kw)


def _all_header_text(resp: Any) -> str:
    return "\n".join(f"{k}: {v}" for k, v in resp.headers.get_all())


# --- settings and frame-ancestors ---------------------------------------------------------------


def test_settings_schema_forbids_extras_and_reads_bundle_settings(tmp_path: Path) -> None:
    """SubPortSettings is extra=forbid, holds SecretRef names only, and loads from bundle_settings."""
    env = _secret_file(tmp_path, "cpa.env", f"CPA_MANAGEMENT_KEY={_CPA_KEY}\n")
    cfg = _config(tmp_path, {"cpa_management_key": _dotenv_ref(env, "cpa-key", "CPA_MANAGEMENT_KEY"),
                             "cpa_auto_login": False})
    settings = load_subport_settings(cfg)
    assert settings.cpa_management_key is not None and settings.cpa_management_key.name == "cpa-key"
    assert settings.cpa_auto_login is False and settings.admin_stream_max_seconds == 300.0
    assert _CPA_KEY not in settings.model_dump_json()
    assert load_subport_settings(_config(tmp_path)) == SubPortSettings()
    assert settings.admin_credential_refs("unknown") == (None, None)
    fake_ref = _dotenv_ref(tmp_path / "absent.env", "gw-password", "ADMIN_PASSWORD")
    creds = SubPortSettings.model_validate({"admin_sessions": {"gw": {"password": fake_ref}}})
    username, password = creds.admin_credential_refs("gw")
    assert username is None and password is not None and password.name == "gw-password"
    assert creds.admin_credential_refs("a2a") == (None, None)
    for bad in ({"admin_sessions": {"unknown": {}}}, {"admin_sessions": {"cpa": {}}},
                {"admin_sessions": {"gw": {"password": "plain"}}},
                {"admin_sessions": {"gw": {"env_file": "old"}}}, {"a2a_env_file": "old"},
                {"a2a_admin_password": fake_ref}, {"admin_stream_max_seconds": 0}):
        with pytest.raises(ValueError):
            SubPortSettings.model_validate(bad)
    with pytest.raises(ValueError):
        load_subport_settings(_config(tmp_path, {"cpa_management_key_literal": "x"}))
    with pytest.raises(ValueError):
        create_subport_proxy_app(_config(tmp_path, {"unknown": 1}),
                                 SubPortProxySpec(name="cpa", port_offset=2, upstream_url="http://127.0.0.1:1"),
                                 main_origin=_ORIGIN)


def test_frame_ancestors_lists_every_configured_origin_and_main_port_twins(tmp_path: Path) -> None:
    """'self' + main + every allowed origin; explicit main-port origins also get the other scheme."""
    origins = {_ORIGIN, "http://127.0.0.1:8850", "https://phone.example.invalid", "http://localhost:9999"}
    policy = frame_ancestors_policy(_ORIGIN, origins)
    tokens = policy.split()
    assert tokens[0] == "frame-ancestors" and tokens[1] == "'self'"
    expected = {
        _ORIGIN, "http://workspace.example.invalid:8850",
        "http://127.0.0.1:8850", "https://127.0.0.1:8850",
        "https://phone.example.invalid", "http://localhost:9999",
    }
    assert set(tokens[2:]) == expected and len(tokens[2:]) == len(expected)
    # Default ports never produce a twin; an explicit workspace_port overrides the main origin's.
    assert frame_ancestors_policy("https://workspace.example.invalid", {"https://workspace.example.invalid"}) == \
        "frame-ancestors 'self' https://workspace.example.invalid"
    assert "https://localhost:9999" in frame_ancestors_policy(_ORIGIN, origins, workspace_port=9999)
    with pytest.raises(ValueError):
        frame_ancestors_policy("not an origin", origins)

    config = _config(tmp_path, origins=origins)

    async def run() -> None:
        async with _proxy_stack(config, "bifrost", _Upstream().app()) as (client, base, _, _):
            resp = await _get(client, base + "/data", _cookie(config), headers={"Sec-Fetch-Site": "same-origin"},
                              )
            assert resp.code == 200
            assert resp.headers.get_list("Content-Security-Policy") == [policy]
            assert "X-Frame-Options" not in resp.headers
            # Host header spoofing never changes the policy.
            spoof = await client.fetch(base + "/data", headers={"Sec-Fetch-Site": "same-origin",
                                                                  "Cookie": _cookie(config),
                                                                  "Host": "evil.example.invalid:8850"},
                                       raise_error=False)
            assert spoof.headers.get("Content-Security-Policy") == policy

    asyncio.run(run())


# --- CPA -------------------------------------------------------------------------------------------


def test_cpa_management_key_xff_strip_conditional_and_auto_login(tmp_path: Path) -> None:
    """Key only on /v0/management*, X-Forwarded-* stripped, seed only in 200 text/html, never in headers."""
    env = _secret_file(tmp_path, "cpa.env", f"# comment\nCPA_MANAGEMENT_KEY={_CPA_KEY}\n")
    config = _config(tmp_path, {"cpa_management_key": _dotenv_ref(env, "cpa-key", "CPA_MANAGEMENT_KEY")})
    up = _Upstream()
    spoof = {"Authorization": "Bearer browser-spoof", "X-Forwarded-For": "100.64.0.9",
             "X-Forwarded-Host": "phone.example.invalid", "X-Forwarded-Proto": "https", "X-Real-IP": "100.64.0.9"}

    async def run() -> None:
        async with _proxy_stack(config, "cpa", up.app()) as (client, base, _, _):
            cookie = _cookie(config)
            for path in ("/v0/management", "/v0/management/config"):
                resp = await _get(client, base + path, cookie, headers={**_SUBRESOURCE, **spoof,
                                                                         "If-None-Match": '"v1"'})
                assert resp.code == 200 and resp.body == b'{"ok":true}'
                got = up.last(path)["headers"]
                assert got["authorization"] == f"Bearer {_CPA_KEY}"
                assert not {"x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip"} & set(got)
                assert "if-none-match" not in got
                assert _CPA_KEY not in _all_header_text(resp)
                # Every CPA response drops validators and is never cached while the key is configured.
                assert "ETag" not in resp.headers and resp.headers.get("Cache-Control") == "no-store"
            for path in ("/v0/managementx", "/v1/models"):
                await _get(client, base + path, cookie, headers={**_SUBRESOURCE, **spoof})
                assert up.last(path)["headers"].get("authorization") == "Bearer browser-spoof"

            page = await _get(client, base + "/management.html?_=1", cookie, headers=_IFRAME_NAV)
            assert page.code == 200
            assert page.body.count(b"<head><script>(function(){var K=") == 1
            assert f'var K="{_CPA_KEY}"'.encode() in page.body
            assert page.body.count(assets.SVC_RELOAD_TOKEN) == 1
            assert b"ws-code-close" not in page.body and b"ws-narrow-fix" not in page.body
            assert _CPA_KEY not in _all_header_text(page)
            assert "ETag" not in page.headers and page.headers.get("Cache-Control") == "no-store"

            for path in ("/app.js", "/missing.html"):
                other = await _get(client, base + path, cookie)
                assert _CPA_KEY.encode() not in other.body
            assert (await _get(client, base + "/app.js", cookie)).body == _JS
            # The rewrite layer itself refuses non-200 or compressed HTML, independent of buffering.
            req = inject.RewriteRequest(name="cpa", method="GET", path="/x.html", uri="/x.html", cpa_seed_key=_CPA_KEY)
            assert _CPA_KEY.encode() not in inject.rewrite_body(req, 404, "text/html", None, _HTML).body
            assert _CPA_KEY.encode() not in inject.rewrite_body(req, 200, "text/html", "gzip", _HTML).body
            assert _CPA_KEY.encode() not in inject.rewrite_body(req, 200, "application/json", None, _HTML).body
            assert _CPA_KEY.encode() in inject.rewrite_body(req, 200, "text/html; charset=utf-8", None, _HTML).body

            # embed_only: a top-level navigation never reaches the upstream.
            before = len(up.requests)
            top = await _get(client, base + "/management.html", cookie,
                             headers={"Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "navigate",
                                      "Sec-Fetch-Dest": "document"})
            assert top.code == 403 and len(up.requests) == before

    asyncio.run(run())


def test_cpa_negative_controls_auto_login_off_key_absent_and_unreadable_key(tmp_path: Path) -> None:
    """Removing the setting/secret removes the injection; an unreadable key fails closed with 503."""
    env = _secret_file(tmp_path, "cpa.env", f"CPA_MANAGEMENT_KEY={_CPA_KEY}\n")
    ref = _dotenv_ref(env, "cpa-key", "CPA_MANAGEMENT_KEY")

    async def fetch_pair(config: WorkspaceConfig, up: _Upstream) -> tuple[Any, dict[str, str]]:
        async with _proxy_stack(config, "cpa", up.app()) as (client, base, _, _):
            page = await _get(client, base + "/management.html", _cookie(config), headers=_IFRAME_NAV)
            api = await _get(client, base + "/v0/management/config", _cookie(config),
                             headers={**_SUBRESOURCE, "Authorization": "Bearer typed-by-user"})
            return page, {"code": str(api.code), **up.last("/v0/management/config")["headers"]} \
                if api.code == 200 else {"code": str(api.code), "body": api.body.decode()}

    async def run() -> None:
        off_page, off_api = await fetch_pair(_config(tmp_path, {"cpa_management_key": ref, "cpa_auto_login": False}),
                                             _Upstream())
        assert b"var K=" not in off_page.body and off_page.body.count(assets.SVC_RELOAD_TOKEN) == 1
        assert off_api["authorization"] == f"Bearer {_CPA_KEY}"

        none_page, none_api = await fetch_pair(_config(tmp_path), _Upstream())
        assert b"var K=" not in none_page.body
        # Without a configured key the browser's own login header passes through (manual login).
        assert none_api["authorization"] == "Bearer typed-by-user"

        missing = _config(tmp_path, {"cpa_management_key": {**ref, "location": str(tmp_path / "absent.env")}})
        missing_page, missing_api = await fetch_pair(missing, _Upstream())
        assert b"var K=" not in missing_page.body and missing_api["authorization"] == "Bearer typed-by-user"

        os.chmod(env, 0o644)
        bad_page, bad_api = await fetch_pair(_config(tmp_path, {"cpa_management_key": ref}), _Upstream())
        assert bad_page.code == 503 and bad_api["code"] == "503"
        assert "cpa-key" in bad_api["body"] and _CPA_KEY not in bad_api["body"]

    asyncio.run(run())


# --- Bifrost -----------------------------------------------------------------------------------------


def test_bifrost_setup_token_scope_drop_and_ws_injection(tmp_path: Path) -> None:
    """Token only on /api and /api/..., browser copies always dropped, never reflected, sent on WS."""
    env = _secret_file(tmp_path, "bifrost.env", f"BIFROST_SETUP_TOKEN={_BIFROST_TOKEN}\n")
    config = _config(tmp_path, {"bifrost_setup_token": _dotenv_ref(env, "bifrost-token", "BIFROST_SETUP_TOKEN")})
    up = _Upstream()

    async def run() -> None:
        async with _proxy_stack(config, "bifrost", up.app()) as (client, base, ws_base, _):
            cookie = _cookie(config)
            hdrs = {"Sec-Fetch-Site": "same-origin", "X-Bifrost-Setup-Token": "browser-spoof",
                    "X-Forwarded-For": "100.64.0.9"}
            for path, expected in (("/api", _BIFROST_TOKEN), ("/api/providers", _BIFROST_TOKEN),
                                   ("/apix", None), ("/v1/chat/completions", None)):
                resp = await _get(client, base + path, cookie, headers=hdrs)
                got = up.last(path)["headers"]
                assert got.get("x-bifrost-setup-token") == expected
                assert _BIFROST_TOKEN not in _all_header_text(resp) and _BIFROST_TOKEN.encode() not in resp.body
                # X-Forwarded-* is stripped only for CPA; Bifrost keeps the client address.
                assert got.get("x-forwarded-for") == "100.64.0.9"

            # Page navigations drop conditional headers (full body for the reload bridge); assets keep them.
            await _get(client, base + "/workspace/logs", cookie,
                       headers={**_IFRAME_NAV, "If-None-Match": '"v1"', "Range": "bytes=0-1"})
            assert not {"if-none-match", "range"} & set(up.last("/workspace/logs")["headers"])
            await _get(client, base + "/assets/x.js", cookie,
                       headers={"Sec-Fetch-Site": "same-origin", "If-None-Match": '"v1"'})
            assert up.last("/assets/x.js")["headers"]["if-none-match"] == '"v1"'

            page = await _get(client, base + "/", cookie, headers={"Sec-Fetch-Site": "same-origin"})
            # Every Bifrost build gets the stylesheet, the refresh hook and the reload bridge.
            assert page.body.count(b'<style id="ws-narrow-fix">') == 1
            assert page.body.count(assets.BIFROST_REFRESH_TOKEN) == 1
            assert page.body.count(assets.SVC_RELOAD_TOKEN) == 1
            assert page.headers.get("Cache-Control") == "no-store" and "ETag" not in page.headers
            assert b"ws-code-close" not in page.body and b"var K=" not in page.body

            sock = await websocket_connect(HTTPRequest(
                ws_base + "/ws?ticket=t1", headers={"Origin": _ORIGIN, "Cookie": f"{cookie}; upstream_pref=dark"}))
            try:
                await sock.write_message("ping")
                assert await asyncio.wait_for(sock.read_message(), _TIMEOUT) == "echo:ping"
            finally:
                sock.close()
            ws_seen = up.ws[-1]
            assert ws_seen["headers"].get("x-bifrost-setup-token") == _BIFROST_TOKEN
            # Upstream cookies are relayed on WS, while workspace session cookies and browser Origin are stripped.
            assert "origin" not in ws_seen["headers"]
            assert ws_seen["headers"].get("cookie") == "upstream_pref=dark"

        # Negative control: no token configured -> nothing injected, browser copy still dropped.
        bare = _Upstream()
        async with _proxy_stack(_config(tmp_path), "bifrost", bare.app()) as (client, base, _, _):
            await _get(client, base + "/api/providers", _cookie(config),
                       headers={"Sec-Fetch-Site": "same-origin", "X-Bifrost-Setup-Token": "browser-spoof"})
            assert "x-bifrost-setup-token" not in bare.last("/api/providers")["headers"]

    asyncio.run(run())


def test_bifrost_injection_needs_no_build_pin_and_only_touches_bifrost_html() -> None:
    """Any Bifrost HTML build gets the stylesheet, refresh hook and reload bridge once; nothing else is rewritten."""
    req = inject.RewriteRequest(name="bifrost", method="GET", path="/workspace/dashboard", uri="/workspace/dashboard")
    for build in (b"index-C99PhBy1", b"index-yRd5oBod", b"some-future-build"):
        shell = (b'<!doctype html><html><head><script type="module" crossorigin src="/assets/' + build
                 + b'.js"></script></head><body><div id="root"></div></body></html>')
        result = inject.rewrite_body(req, 200, "text/html; charset=utf-8", None, shell)
        head = result.body.split(b"</head>", 1)[0]
        assert head.count(assets.BIFROST_REFRESH_TOKEN) == 1 and head.count(assets.SVC_RELOAD_TOKEN) == 1
        assert head.count(b'id="ws-narrow-fix"') == 1
        # A classic inline script: it runs before the app's deferred module scripts execute.
        assert b'<script id="ws-dashboard-refresh">' in head
        assert result.no_store and result.drop_integrity
        assert inject.rewrite_body(req, 200, "text/html", None, result.body).body == result.body
    # Fixed bytes only: the injected hook is identical whatever the request path or query.
    odd = inject.RewriteRequest(name="bifrost", method="GET", path="/x", uri="/x?q=%3Cscript%3E")
    assert inject.rewrite_body(odd, 200, "text/html", None, shell).body == result.body
    js = b'console.log("x")'
    untouched = inject.rewrite_body(req, 200, "text/javascript", None, js)
    assert untouched.body == js and not untouched.drop_integrity and not untouched.no_store
    page = b"<html><head></head><body></body></html>"
    for status, ctype, encoding in ((404, "text/html", None), (200, "text/html", "gzip"), (200, "application/json", None)):
        assert assets.BIFROST_REFRESH_TOKEN not in inject.rewrite_body(req, status, ctype, encoding, page).body
    for name in ("cpa", "a2a", "gw", "gwlogin", "code"):
        other = inject.RewriteRequest(name=name, method="GET", path="/", uri="/")
        body = inject.rewrite_body(other, 200, "text/html", None, page).body
        assert assets.BIFROST_REFRESH_TOKEN not in body and b"ws-narrow-fix" not in body
    assert not req.always_no_store and req.wants_body(200, "text/html", None) and not req.wants_body(200, "text/javascript", None)


# --- code-server -----------------------------------------------------------------------------------


def test_code_injection_idempotent_and_never_on_other_proxies(tmp_path: Path) -> None:
    """Workbench gate + takeover + close exactly once; non-HTML untouched; ws_code_inst stripped."""
    once = inject.inject_code(_WORKBENCH)
    assert inject.inject_code(once) == once
    assert once.count(b'id="ws-code-close"') == 1 and once.count(b'id="ws-code-takeover"') == 1
    assert b'data-ws-gated="./static/out/vs/code/browser/workbench/workbench.js"' in once
    assert b'<script type="module" src="' not in once
    plain = inject.inject_code(_HTML)
    assert b"ws-code-close" in plain and b"ws-code-takeover" not in plain
    assert inject.pop_query_param("/a?flag&ws_code_inst=x1&k=%2F", "ws_code_inst") == ("x1", "/a?flag&k=%2F")
    config = _config(tmp_path)
    up = _Upstream()

    async def run() -> None:
        owner = CodeOwnerService(tmp_path / "owner.json")
        async with _proxy_stack(config, "code", up.app(), code_owner=owner) as (client, base, ws_base, _):
            cookie = _cookie(config)
            page = await _get(client, base + "/workbench", cookie, headers={"Sec-Fetch-Site": "same-origin"})
            assert page.body == once
            js = await _get(client, base + "/static/app.js", cookie, headers={"Sec-Fetch-Site": "same-origin"})
            assert js.body == _JS and js.headers.get("ETag") == '"v1"'
            await _get(client, base + "/inspect?flag&ws_code_inst=abcdefgh&keep=1", cookie,
                       headers={"Sec-Fetch-Site": "same-origin"})
            assert up.last("/inspect")["query"] == "flag&keep=1"

            claim = await client.fetch(base + "/__ws/code/claim", method="POST",
                                       body=json.dumps({"inst": "instwave8"}),
                                       headers={"Sec-Fetch-Site": "same-origin", "Cookie": cookie})
            assert json.loads(claim.body)["owner"] == "instwave8"
            sock = await websocket_connect(HTTPRequest(ws_base + "/?ws_code_inst=instwave8&reconnectionToken=r",
                                                       headers={"Origin": _ORIGIN, "Cookie": cookie}))
            try:
                await sock.write_message("hi")
                assert await asyncio.wait_for(sock.read_message(), _TIMEOUT) == "echo:hi"
            finally:
                sock.close()
            assert up.ws[-1]["query"] == "reconnectionToken=r"
            assert "origin" not in up.ws[-1]["headers"]

        for name in ("bifrost", "cpa", "a2a", "gw", "gwlogin"):
            other = _Upstream()
            async with _proxy_stack(config, name, other.app()) as (client, base, _, _):
                resp = await _get(client, base + "/workbench", _cookie(config),
                                  headers=_IFRAME_NAV if name != "bifrost" else {"Sec-Fetch-Site": "same-origin"})
                assert b"ws-code-close" not in resp.body and b"ws-code-takeover" not in resp.body

    asyncio.run(run())


def test_code_owner_legacy_protocol_handover_snapshot_and_long_poll(tmp_path: Path) -> None:
    """claim waits for the predecessor's final state, returns it as snapshot; owner poll reports displaced."""
    config = _config(tmp_path)
    rows = [["workbench.panel", "open"], ["editors", "a.py"]]

    async def run() -> None:
        owner = CodeOwnerService(tmp_path / "owner.json")
        async with _proxy_stack(config, "code", _Upstream().app(), code_owner=owner) as (client, base, _, _):
            cookie = _cookie(config)

            async def post(action: str, body: dict[str, Any]) -> Any:
                return await client.fetch(base + "/__ws/code/" + action, method="POST", body=json.dumps(body),
                                          headers={"Sec-Fetch-Site": "same-origin", "Cookie": cookie},
                                          raise_error=False, request_timeout=10)

            assert json.loads((await post("claim", {"inst": "insta111"})).body)["snapshot"] is None
            state = {"inst": "insta111", "key": "/|/repo", "browser": "browsera", "db": "vscode-web-state-db-x",
                     "rows": rows, "final": False}
            assert json.loads((await post("state", state)).body)["ok"] is True
            assert (await post("state", {"inst": "insta111", "rows": rows})).code == 400

            started = time.monotonic()
            claim_b = asyncio.ensure_future(post("claim", {"inst": "instb222"}))
            await asyncio.sleep(0.2)
            poll = await client.fetch(base + "/__ws/code/owner?inst=insta111&now=1",
                                      headers={"Sec-Fetch-Site": "same-origin", "Cookie": cookie})
            polled = json.loads(poll.body)
            assert polled["owner"] is False and polled["owner_id"] == "instb222" and polled["displaced"] is True
            # A non-final upload from the displaced owner is refused (legacy 200 {"ok": false}); its final
            # handover is accepted.
            refused = await post("state", state)
            assert refused.code == 200 and json.loads(refused.body) == {"ok": False}
            final_rows = rows + [["cursor", "12"]]
            assert json.loads((await post("state", {**state, "rows": final_rows, "final": True})).body)["ok"] is True
            await post("released", {"inst": "insta111"})
            reply = json.loads((await claim_b).body)
            assert time.monotonic() - started < 2.4  # woke on handover, not on the 2.5 s window
            assert reply["owner"] == "instb222" and reply["evicted"] == "insta111"
            assert reply["snapshot"]["rows"] == final_rows and reply["snapshot"]["browser"] == "browsera"

            t0 = time.monotonic()
            pending = await client.fetch(base + "/__ws/code/owner?inst=instb222&timeout=0.3",
                                         headers={"Sec-Fetch-Site": "same-origin", "Cookie": cookie})
            assert json.loads(pending.body)["owner"] is True and time.monotonic() - t0 >= 0.25
            # A release notice keeps ownership (legacy): the page reloads and reconnects under the same id.
            assert json.loads((await post("released", {"inst": "instb222"})).body) == {"ok": True}
            assert owner.owner() == "instb222"
            t1 = time.monotonic()
            unowned = await client.fetch(base + "/__ws/code/owner?inst=instb222&timeout=0.3",
                                         headers={"Sec-Fetch-Site": "same-origin", "Cookie": cookie})
            assert json.loads(unowned.body)["owner"] is True and time.monotonic() - t1 >= 0.25

            closed = await client.fetch(base + "/__ws/code/evicted?closed=1",
                                        headers={"Sec-Fetch-Site": "same-origin", "Cookie": cookie})
            assert "代码层已关闭".encode() in closed.body
            evicted = await client.fetch(base + "/__ws/code/evicted",
                                         headers={"Sec-Fetch-Site": "same-origin", "Cookie": cookie})
            assert "代码已在另一处打开".encode() in evicted.body and "在此处接管".encode() in evicted.body
            big = await post("state", {"inst": "instb222", "pad": "x" * (2 * 1024 * 1024 + 70_000)})
            assert big.code == 413

    asyncio.run(run())


# --- Profile-driven admin proxies ------------------------------------------------------------------


class _AdminUpstream:
    """Fake admin plane with login, revocation, SSE events, and a login-view socket."""

    def __init__(self, cookie_name: str) -> None:
        self.cookie_name = cookie_name
        self.logins: list[dict[str, Any]] = []
        self.valid: set[str] = set()
        self.reject_all = False
        self.seen: list[dict[str, Any]] = []
        self.ws_cookies: list[str | None] = []
        self.events_release = asyncio.Event()

    def app(self) -> web.Application:
        state = self

        def authed(handler: web.RequestHandler) -> bool:
            tok = handler.get_cookie(state.cookie_name)
            return not state.reject_all and tok in state.valid

        class Login(web.RequestHandler):
            async def post(self) -> None:
                await asyncio.sleep(0.2)
                state.logins.append({"headers": {k.lower(): v for k, v in self.request.headers.get_all()},
                                     "body": self.request.body})
                body = json.loads(self.request.body)
                if body.get("password") != _ADMIN_PASSWORD:
                    self.set_status(401)
                    return
                tok = f"tok{len(state.logins)}"
                state.valid = {tok}
                self.add_header("Set-Cookie", f"{state.cookie_name}={tok}; Path=/; HttpOnly")
                self.write({"ok": True})

        class Api(web.RequestHandler):
            def compute_etag(self) -> None:
                return None

            async def get(self, path: str) -> None:
                state.seen.append({"path": self.request.path,
                                   "headers": {k.lower(): v for k, v in self.request.headers.get_all()}})
                if self.request.path == "/api/auth/session":
                    self.set_header("Content-Type", "application/json")
                    self.write(b'{"authenticated":true}' if authed(self) else b'{"authenticated": false}')
                    return
                if self.request.path == "/api/stalled-html":
                    self.set_header("Content-Type", "text/html")
                    self.write(b"<!doctype html><html><head>")
                    await self.flush()
                    await state.events_release.wait()
                    return
                if self.request.path == "/api/events":
                    if not authed(self):
                        self.set_status(401)
                        self.write({"error": "admin_login_required"})
                        return
                    self.set_header("Content-Type", "text/event-stream")
                    self.write(b"event: snap\ndata: 1\n\n")
                    await self.flush()
                    await state.events_release.wait()
                    self.write(b"data: 2\n\n")
                    return
                if self.request.path == "/":
                    self.set_header("Content-Type", "text/html")
                    self.write(_HTML)
                    return
                if not authed(self):
                    self.set_status(401)
                    self.write({"error": "admin_login_required"})
                    return
                self.add_header("Set-Cookie", f"{state.cookie_name}=rotated; Path=/")
                self.add_header("Set-Cookie", f"theme={state.cookie_name}; Path=/")
                self.write({"accounts": []})

            post = get

        class LoginView(websocket.WebSocketHandler):
            def check_origin(self, origin: str) -> bool:
                return True

            def open(self, *_a: Any) -> None:
                state.ws_cookies.append(self.request.headers.get("Cookie"))
                state.seen.append({"path": self.request.path,
                                   "headers": {k.lower(): v for k, v in self.request.headers.get_all()}})

        return web.Application([
            (r"/api/auth/login", Login),
            routing.Rule(_IsUpgrade(), LoginView),
            (r"/(.*)", Api),
        ])


def _admin_refs(env: Path, name: str) -> dict[str, dict[str, Any]]:
    return {"username": _dotenv_ref(env, f"{name}-user", "ADMIN_USERNAME"),
            "password": _dotenv_ref(env, f"{name}-password", "ADMIN_PASSWORD")}


def _admin_config(tmp_path: Path, name: str, **extra: Any) -> WorkspaceConfig:
    env = _secret_file(tmp_path, f"{name}.env", f'ADMIN_USERNAME=operator\nADMIN_PASSWORD="{_ADMIN_PASSWORD}"\n')
    return _config(tmp_path, {"admin_sessions": {name: _admin_refs(env, name)}, **extra})


_ADMIN_PROFILES = [("a2a", "aistudio_admin"), ("gw", "gw_admin")]


@pytest.mark.parametrize(("name", "cookie_name"), _ADMIN_PROFILES)
def test_admin_session_login_inject_relogin_and_cookie_isolation(tmp_path: Path, name: str, cookie_name: str) -> None:
    """Login request, shared login under concurrency, single re-login, cookies isolated both ways."""
    config = _admin_config(tmp_path, name)
    up = _AdminUpstream(cookie_name)

    async def run() -> None:
        async with _proxy_stack(config, name, up.app()) as (client, base, _, _):
            cookie = _cookie(config)
            hdrs = {**_SUBRESOURCE, "Cookie": f"{cookie}; {cookie_name}=forged; browser_only=not-forwarded"}
            results = await asyncio.gather(*[
                client.fetch(base + "/api/accounts", headers=hdrs, raise_error=False) for _ in range(5)])
            assert [r.code for r in results] == [200] * 5
            assert len(up.logins) == 1
            login = up.logins[0]
            host = base.split("//", 1)[1]
            up_host = login["headers"]["host"]
            assert login["headers"]["origin"] == f"http://{up_host}"
            assert login["headers"]["content-type"] == "application/json"
            assert json.loads(login["body"]) == {"username": "operator", "password": _ADMIN_PASSWORD,
                                                 "remember": False}
            got = up.seen[-1]["headers"]
            assert got["cookie"] == f"{cookie_name}=tok1" and got["host"] == host
            set_cookies = results[0].headers.get_list("Set-Cookie")
            assert set_cookies == [f"theme={cookie_name}; Path=/"]
            assert all(_ADMIN_PASSWORD.encode() not in r.body for r in results)

            # Simulate the admin sessions invalidated when the upstream config changes.
            up.valid.clear()
            again = await client.fetch(base + "/api/accounts", headers=hdrs, raise_error=False)
            assert again.code == 200 and len(up.logins) == 2

            up.valid.clear()
            session = await client.fetch(base + "/api/auth/session", headers=hdrs, raise_error=False)
            assert session.body == b'{"authenticated":true}' and len(up.logins) == 3

            # One expiry seen by many concurrent requests costs exactly one login.
            up.valid.clear()
            burst = await asyncio.gather(*[
                client.fetch(base + "/api/accounts", headers=hdrs, raise_error=False) for _ in range(4)])
            assert [r.code for r in burst] == [200] * 4 and len(up.logins) == 4

            up.reject_all = True
            rejected = await client.fetch(base + "/api/accounts", headers=hdrs, raise_error=False)
            assert rejected.code == 401 and len(up.logins) == 5  # exactly one re-login, then relayed
            up.reject_all = False

            page = await client.fetch(base + "/", headers={**_IFRAME_NAV, "Cookie": cookie}, raise_error=False)
            assert page.body.count(assets.SVC_RELOAD_TOKEN) == 1 and b"var K=" not in page.body

    asyncio.run(run())


@pytest.mark.parametrize(("name", "cookie_name"), _ADMIN_PROFILES)
def test_admin_sse_relays_incrementally_relogins_and_caps_duration(tmp_path: Path, name: str, cookie_name: str) -> None:
    """Event stream re-logins on the first 401, relays the first event before upstream ends, honours the cap."""
    # The relogin fits the normal deadline; only the confirmed stream outlives it.
    config = _admin_config(tmp_path, name, request_timeout_s=0.5, admin_stream_max_seconds=1.2)
    up = _AdminUpstream(cookie_name)

    async def run() -> None:
        async with _proxy_stack(config, name, up.app()) as (client, base, ws_base, _):
            cookie = _cookie(config)
            hdrs = {**_SUBRESOURCE, "Cookie": cookie, "Accept": "text/event-stream"}
            await client.fetch(base + "/api/auth/session", headers={**_SUBRESOURCE, "Cookie": cookie})
            up.valid.clear()
            first: asyncio.Queue[bytes] = asyncio.Queue()
            fut = client.fetch(HTTPRequest(base + "/api/events", headers=hdrs, request_timeout=10,
                                           streaming_callback=first.put_nowait), raise_error=False)
            chunk = await asyncio.wait_for(first.get(), _TIMEOUT)
            assert b"data: 1" in chunk and len(up.logins) == 2
            t0 = time.monotonic()
            resp = await asyncio.wait_for(fut, _TIMEOUT)
            assert resp.code == 200 and 0.75 <= time.monotonic() - t0 < 3.0  # past the request deadline, capped at 1.2 s
            assert resp.headers.get("Cache-Control") == "no-store"
            stalled = await client.fetch(HTTPRequest(base + "/api/stalled-html", headers=hdrs, request_timeout=_TIMEOUT),
                                         raise_error=False)
            assert stalled.code == 502 and "TimeoutError" in stalled.body.decode()
            up.events_release.set()

            sock = await websocket_connect(HTTPRequest(ws_base + "/api/login-view/probe",
                                                       headers={"Origin": _ORIGIN, "Cookie": cookie}))
            sock.close()
            await asyncio.sleep(0.05)
            assert up.ws_cookies[-1] == f"{cookie_name}=tok2"
            assert "origin" not in up.seen[-1]["headers"]

    asyncio.run(run())


@pytest.mark.parametrize(("name", "cookie_name", "label"), [
    ("a2a", "aistudio_admin", "AI Studio"), ("gw", "gw_admin", "Gemini Web"),
])
def test_admin_missing_credentials_returns_503_explanation(tmp_path: Path, name: str, cookie_name: str, label: str) -> None:
    """No password SecretRef (or an absent file) yields 503 without contacting upstream."""
    up = _AdminUpstream(cookie_name)

    async def run() -> None:
        absent = tmp_path / "absent.env"
        for proxies, source in (({}, f"proxies.admin_sessions.{name}.password"),
                                ({"admin_sessions": {name: _admin_refs(absent, name)}}, str(absent))):
            config = _config(tmp_path, proxies)
            async with _proxy_stack(config, name, up.app()) as (client, base, _, _):
                resp = await _get(client, base + "/api/accounts", _cookie(config))
                assert resp.code == 503 and resp.body.startswith(label.encode())
                assert "工作台无法获取登录会话".encode() in resp.body and source.encode() in resp.body
                assert resp.headers.get("Content-Type", "").startswith("text/plain")
        assert up.logins == [] and up.seen == []

    asyncio.run(run())


def test_admin_expiry_uses_profile_session_path() -> None:
    profile = WebAdminProfile(cookie="fake", session_path="/auth/session")
    assert needs_relogin("/auth/session", 200, b'{"authenticated": false}', profile=profile)
    assert not needs_relogin("/api/auth/session", 200, b'{"authenticated": false}', profile=profile)
    assert not needs_relogin("/auth/session", 401, b'{"error":"permission_denied"}', profile=profile)


# --- legacy parity: code layer (C1) ----------------------------------------------------------------


async def _ws_close_code(url: str, headers: dict[str, str]) -> int | None:
    sock = await websocket_connect(HTTPRequest(url, headers=headers, connect_timeout=_TIMEOUT, request_timeout=_TIMEOUT))
    try:
        assert await asyncio.wait_for(sock.read_message(), _TIMEOUT) is None
        return sock.close_code
    finally:
        sock.close()


def test_code_owner_wire_is_the_legacy_boolean_and_admission_rule(tmp_path: Path) -> None:
    """owner=bool, 400 without inst, untagged sockets admitted then dropped by a claim, release keeps ownership."""
    config = _config(tmp_path)
    up = _Upstream()

    async def run() -> None:
        owner = CodeOwnerService(tmp_path / "owner.json")
        async with _proxy_stack(config, "code", up.app(), code_owner=owner) as (client, base, ws_base, _):
            cookie = _cookie(config)
            hdrs = {"Sec-Fetch-Site": "same-origin", "Cookie": cookie}
            ws_hdrs = {"Origin": _ORIGIN, "Cookie": cookie}

            async def get(path: str) -> Any:
                return await client.fetch(base + path, headers=hdrs, raise_error=False)

            async def post(action: str, body: dict[str, Any]) -> Any:
                return await client.fetch(base + "/__ws/code/" + action, method="POST", body=json.dumps(body),
                                          headers=hdrs, raise_error=False, request_timeout=10)

            assert (await get("/__ws/code/owner")).code == 400
            assert (await get("/__ws/code/owner?inst=BAD&now=1")).code == 400
            assert (await get("/__ws/code/claim")).code == 404
            # An unclaimed layer evicts nobody; the reply is the legacy boolean and never cached.
            unclaimed = await get("/__ws/code/owner?inst=insta111&now=1")
            assert json.loads(unclaimed.body)["owner"] is True and unclaimed.headers["Cache-Control"] == "no-store"

            untagged = await websocket_connect(HTTPRequest(ws_base + "/socket", headers=ws_hdrs))
            stray = await websocket_connect(HTTPRequest(ws_base + "/socket?ws_code_inst=instz999", headers=ws_hdrs))
            await untagged.write_message("a")
            assert await asyncio.wait_for(untagged.read_message(), _TIMEOUT) == "echo:a"
            assert up.ws[-1]["query"] == "ws_code_inst=instz999" or up.ws[-1]["query"] == ""

            assert (await post("claim", {"inst": "insta111"})).code == 200
            for sock in (untagged, stray):
                assert await asyncio.wait_for(sock.read_message(), _TIMEOUT) is None and sock.close_code == 4409
                sock.close()
            # Another owner's tag is refused at the handshake; untagged sockets still pass (legacy).
            assert await _ws_close_code(ws_base + "/socket?ws_code_inst=instz999", ws_hdrs) == 4409
            late = await websocket_connect(HTTPRequest(ws_base + "/socket", headers=ws_hdrs))
            await late.write_message("b")
            assert await asyncio.wait_for(late.read_message(), _TIMEOUT) == "echo:b"
            late.close()

            mine = await websocket_connect(HTTPRequest(ws_base + "/socket?ws_code_inst=insta111", headers=ws_hdrs))
            assert json.loads((await post("released", {"inst": "insta111"})).body) == {"ok": True}
            await mine.write_message("still")
            assert await asyncio.wait_for(mine.read_message(), _TIMEOUT) == "echo:still"
            again = await websocket_connect(HTTPRequest(ws_base + "/socket?ws_code_inst=insta111", headers=ws_hdrs))
            await again.write_message("re")
            assert await asyncio.wait_for(again.read_message(), _TIMEOUT) == "echo:re"
            assert json.loads((await get("/__ws/code/owner?inst=insta111&now=1")).body)["owner"] is True
            assert json.loads((await get("/__ws/code/owner?inst=instb222&now=1")).body)["owner"] is False

            # The released page's successor claim skips the 2.5 s wait and drops the old sockets.
            t0 = time.monotonic()
            assert (await post("claim", {"inst": "instb222"})).code == 200
            assert time.monotonic() - t0 < 2.0
            for sock in (mine, again):
                assert await asyncio.wait_for(sock.read_message(), _TIMEOUT) is None and sock.close_code == 4409
                sock.close()
            # A stale owner's state is refused with the legacy 200 {"ok": false}, even when malformed.
            stale = await post("state", {"inst": "insta111", "rows": "not-a-list"})
            assert stale.code == 200 and json.loads(stale.body) == {"ok": False}

    asyncio.run(run())


def test_code_owner_legacy_snapshot_migrates_once_and_owner_query_contract(tmp_path: Path) -> None:
    """The legacy {owner, snapshot} file is imported once (0600, source untouched); owner_query validates inst."""
    rows = [["editors", "a.py"]]
    legacy = tmp_path / "legacy" / "code-owner.json"
    legacy.parent.mkdir()
    snapshot = {"inst": "instold1", "key": "/|/repo", "browser": "b1", "db": "vscode-web-state-db-x",
                "rows": rows, "at": 1}
    legacy.write_text(json.dumps({"owner": "instold1", "snapshot": snapshot}), encoding="utf-8")
    before = legacy.read_bytes()
    state = tmp_path / "state" / "code-owner.json"

    svc = CodeOwnerService(state, legacy_path=legacy)
    assert svc.owner() == "instold1" and svc.claim_snapshot("instnew1")["rows"] == rows
    assert svc.claim_snapshot("instold1") is None
    assert (os.lstat(state).st_mode & 0o777) == 0o600 and legacy.read_bytes() == before
    # Once the new file exists the legacy file is never read again.
    legacy.write_text(json.dumps({"owner": "instother", "snapshot": None}), encoding="utf-8")
    assert migrate_legacy_owner_file(legacy, state) is False
    assert CodeOwnerService(state, legacy_path=legacy).owner() == "instold1"

    # Invalid owner ids and snapshots are dropped; symlinked sources are refused.
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"owner": "BAD!", "snapshot": {"db": "wrong"}}), encoding="utf-8")
    assert migrate_legacy_owner_file(bad, tmp_path / "s2" / "o.json") is True
    assert json.loads((tmp_path / "s2" / "o.json").read_text()) == {"owner": None, "generation": 0, "state": None}
    link = tmp_path / "link.json"
    link.symlink_to(legacy)
    assert migrate_legacy_owner_file(link, tmp_path / "s3" / "o.json") is False
    assert not (tmp_path / "s3" / "o.json").exists()

    # for_config reads proxies.legacy_code_owner_file and lands at <state_dir>/code-owner.json.
    legacy.write_text(json.dumps({"owner": "instcfg1", "snapshot": None}), encoding="utf-8")
    (tmp_path / "cfg").mkdir()
    cfg = _config(tmp_path / "cfg", {"legacy_code_owner_file": str(legacy)})
    assert CodeOwnerService.for_config(cfg).owner() == "instcfg1"
    assert (cfg.state_dir / "code-owner.json").is_file()

    async def run() -> None:
        for bad_inst in (None, "", "BAD"):
            with pytest.raises(ValueError):
                await owner_query(svc, bad_inst, now=True)
        assert (await owner_query(svc, "instold1", now=True))["owner"] is True
        reply = await owner_query(svc, "instnew1", now=True)
        assert reply["owner"] is False and reply["owner_id"] == "instold1"
        t0 = time.monotonic()
        assert (await owner_query(svc, "instold1", timeout="0.1"))["owner"] is True
        assert time.monotonic() - t0 >= 0.08
        with pytest.raises(ValueError):
            await owner_query(svc, "instold1", timeout="soon")

    asyncio.run(run())


# --- legacy parity: sub-port proxies (W4) ----------------------------------------------------------


def test_missing_server_held_secrets_are_logged_by_name(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Each undeclared, absent, or unreadable proxy secret gets one startup warning; entrances stay quiet."""
    broker = CredentialBroker()
    empty = SubPortSettings()
    specs = {spec.name: spec for spec in default_subport_specs()}
    assert "CPA management key is not configured" in missing_secret_warnings(specs["cpa"], empty, broker)[0]
    assert "Bifrost setup token is not configured" in missing_secret_warnings(specs["bifrost"], empty, broker)[0]
    assert "AI Studio admin password is not configured" in missing_secret_warnings(specs["a2a"], empty, broker)[0]
    assert missing_secret_warnings(specs["code"], empty, broker) == ()
    env = _secret_file(tmp_path, "cpa.env", f"CPA_MANAGEMENT_KEY={_CPA_KEY}\n")
    good = SubPortSettings.model_validate({"cpa_management_key": _dotenv_ref(env, "cpa-key", "CPA_MANAGEMENT_KEY")})
    assert missing_secret_warnings(specs["cpa"], good, broker) == ()
    absent = SubPortSettings.model_validate(
        {"cpa_management_key": _dotenv_ref(tmp_path / "absent.env", "cpa-key", "CPA_MANAGEMENT_KEY")})
    assert "(cpa-key) is absent or empty" in missing_secret_warnings(specs["cpa"], absent, broker)[0]
    os.chmod(env, 0o644)
    assert "(cpa-key) is unreadable" in missing_secret_warnings(specs["cpa"], good, broker)[0]
    assert _CPA_KEY not in " ".join(missing_secret_warnings(specs["cpa"], good, broker))

    assert "Gemini Web admin password is not configured" in missing_secret_warnings(specs["gw"], empty, broker)[0]
    assert missing_secret_warnings(specs["gwlogin"], empty, broker) == ()

    config = _config(tmp_path)
    spec = SubPortProxySpec(name="bifrost", port_offset=1, upstream_url="http://127.0.0.1:1")

    async def run() -> None:
        with caplog.at_level(logging.WARNING, logger="mpworkspace.proxy.app"):
            entrance = create_subport_proxy_app(config, spec, main_origin=_ORIGIN, serve_entrance=True)
            assert not caplog.records
            app = create_subport_proxy_app(config, spec, main_origin=_ORIGIN)
        assert [r.getMessage() for r in caplog.records] == [
            "sub-port proxy bifrost: Bifrost setup token is not configured (proxies.bifrost_setup_token); "
            "the bifrost panel will not be logged in."]
        await close_subport_proxy_app(entrance)
        await close_subport_proxy_app(app)

    asyncio.run(run())


def test_gwlogin_without_env_is_quiet_at_startup_and_recovers(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """An absent helper env is normal; credentials appear at runtime without restarting its proxy."""
    env = tmp_path / "helper.env"
    config = _config(tmp_path, {"admin_sessions": {"gwlogin": _admin_refs(env, "gwlogin")}})
    up = _AdminUpstream("aistudio_admin")

    async def run() -> None:
        with caplog.at_level(logging.WARNING, logger="mpworkspace.proxy"):
            async with _proxy_stack(config, "gwlogin", up.app()) as (client, base, ws_base, app):
                assert not caplog.records
                assert app.settings["subport"].admin_session.profile == AISTUDIO_ADMIN
                cookie = _cookie(config)
                missing = await _get(client, base + "/api/accounts", cookie)
                assert missing.code == 503 and b"Gemini Web login helper" in missing.body
                ws = await websocket_connect(HTTPRequest(ws_base + "/api/login-view/probe", headers={
                    "Origin": _ORIGIN, "Cookie": cookie,
                }))
                assert await asyncio.wait_for(ws.read_message(), _TIMEOUT) is None and ws.close_code == 1011
                assert up.logins == [] and up.ws_cookies == []
                _secret_file(tmp_path, env.name, f"ADMIN_PASSWORD={_ADMIN_PASSWORD}\n")
                ready = await _get(client, base + "/api/accounts", _cookie(config))
                assert ready.code == 200 and len(up.logins) == 1
                assert json.loads(up.logins[0]["body"])["username"] == "admin"

    asyncio.run(run())


def test_subport_listeners_bind_every_host_and_warn_on_bind_failure(tmp_path: Path) -> None:
    """Main port + offset on each listen host, serve entrance on loopback; a failed bind only warns."""
    config = _config(tmp_path)
    upstreams = {spec.name: "http://127.0.0.1:1" for spec in default_subport_specs()}
    calls: list[tuple[int, str]] = []
    warnings: list[str] = []

    def fake_bind(port: int, address: str) -> list:
        calls.append((port, address))
        if address == "192.0.2.1" or port == 20002:
            raise OSError(49, "Can't assign requested address")
        return bind_sockets(0, address="127.0.0.1")

    async def run() -> None:
        startup = await start_subport_proxies(
            config, bound_port=20000, ephemeral=False, hosts=("127.0.0.1", "192.0.2.1"), serve_offset=3,
            code_owner=CodeOwnerService(tmp_path / "o.json"), auth=SessionAuth(config), main_origin=_ORIGIN,
            upstreams=upstreams, bind=fake_bind, warn=warnings.append,
        )
        try:
            assert (20001, "127.0.0.1") in calls and (20001, "192.0.2.1") in calls
            assert (20004, "127.0.0.1") in calls and (20009, "127.0.0.1") in calls and (20010, "127.0.0.1") in calls
            labels = {label for label, _, _ in startup.announcements}
            assert "proxy-cpa" not in labels and {"proxy-bifrost", "proxy-code", "proxy-a2a", "proxy-cpa-serve",
                                                  "proxy-gw", "proxy-gw-serve", "proxy-gwlogin", "proxy-gwlogin-serve"} <= labels
            assert any("20002" in w and "(proxy-cpa)" in w for w in warnings)
            assert sum("192.0.2.1" in w for w in warnings) == 6
            assert len(startup.apps) == 12 and len(startup.servers) == 11
            for name, profile in (("a2a", AISTUDIO_ADMIN), ("gw", GEMINI_WEB_ADMIN), ("gwlogin", AISTUDIO_ADMIN)):
                main, entrance = [app for app in startup.apps if app.settings["subport_spec"].name == name]
                assert entrance.settings["serve_entrance"] and not main.settings["serve_entrance"]
                assert entrance.settings["subport"].admin_session is main.settings["subport"].admin_session
                assert main.settings["subport"].admin_session.profile == profile
        finally:
            await startup.close()
        assert startup.apps == [] and startup.servers == []

    asyncio.run(run())


class _ParityUpstream:
    """Upstream with cache-header-free, slow, large, event-stream and body-echo endpoints."""

    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []

    def app(self) -> web.Application:
        rec = self

        class Http(web.RequestHandler):
            SUPPORTED_METHODS = ("GET", "POST", "DELETE")

            def compute_etag(self) -> None:
                return None

            async def get(self, _path: str) -> None:
                req = self.request
                rec.seen.append({"method": req.method, "path": req.path, "query": req.query, "body": req.body,
                                 "headers": {k.lower(): v for k, v in req.headers.get_all()}})
                if req.path == "/slow":
                    await asyncio.sleep(2.0)
                elif req.path == "/big.json":
                    self.set_header("Content-Type", "application/json")
                    self.write(json.dumps({"pad": "x" * 4096}))
                    return
                elif req.path == "/events":
                    self.set_header("Content-Type", "text/event-stream")
                    self.write(b"data: " + b"y" * 4096 + b"\n\n")
                    return
                self.set_header("Content-Type", "text/plain")
                self.write(b"plain")

            post = delete = get

        class Ws(websocket.WebSocketHandler):
            def check_origin(self, origin: str) -> bool:
                return True

            def open(self, *_args: Any) -> None:
                rec.seen.append({"method": "WS", "path": self.request.path, "query": self.request.query, "body": b"",
                                 "headers": {k.lower(): v for k, v in self.request.headers.get_all()}})

            async def on_message(self, message: str | bytes) -> None:
                await self.write_message(f"echo:{message}")

        return web.Application([routing.Rule(_IsUpgrade(), Ws), (r"/(.*)", Http)])


def test_proxy_timeout_uri_cookie_cache_body_and_gzip_parity(tmp_path: Path) -> None:
    """60 s-class deadline -> legacy 502 text, //x paths intact, cookie relayed, no added no-store, gzip rules."""
    config = _config(tmp_path, {"request_timeout_s": 0.3})
    up = _ParityUpstream()
    assert handlers.PROXY_BODY_LIMIT == 16 * 1024 * 1024 and SubPortSettings().request_timeout_s == 60.0

    async def run() -> None:
        async with _proxy_stack(config, "bifrost", up.app()) as (client, base, ws_base, _):
            cookie = _cookie(config)
            hdrs = {"Sec-Fetch-Site": "same-origin", "Cookie": f"{cookie}; up_session=abc"}

            slow = await client.fetch(base + "/slow", headers=hdrs, raise_error=False)
            assert slow.code == 502 and slow.body.decode().startswith("上游未启动或不可达（")

            plain = await client.fetch(base + "//x/y?q=1", headers=hdrs, raise_error=False)
            assert plain.code == 200 and up.seen[-1]["path"] == "//x/y" and up.seen[-1]["query"] == "q=1"
            assert "Cache-Control" not in plain.headers
            assert up.seen[-1]["headers"].get("cookie") == "up_session=abc"
            sock = await websocket_connect(HTTPRequest(
                ws_base + "//x/ws", headers={"Origin": _ORIGIN, "Cookie": f"{cookie}; up_session=abc"}))
            await sock.write_message("p")
            assert await asyncio.wait_for(sock.read_message(), _TIMEOUT) == "echo:p"
            sock.close()
            assert up.seen[-1]["method"] == "WS" and up.seen[-1]["path"] == "//x/ws"
            assert up.seen[-1]["headers"].get("cookie") == "up_session=abc"

            # Bodies are forwarded for POST/PUT/PATCH/DELETE (CPA v8 deletes credentials with JSON body).
            await client.fetch(base + "/echo", method="DELETE", body=b"zzz", headers=hdrs,
                               allow_nonstandard_methods=True, raise_error=False)
            assert up.seen[-1]["method"] == "DELETE" and up.seen[-1]["body"] == b"zzz"
            await client.fetch(base + "/echo", method="POST", body=b"zzz", headers=hdrs, raise_error=False)
            assert up.seen[-1]["body"] == b"zzz"

            gz_hdrs = {**hdrs, "Accept-Encoding": "gzip"}
            big = await client.fetch(base + "/big.json", headers=gz_hdrs, decompress_response=False, raise_error=False)
            assert big.headers.get("Content-Encoding") == "gzip"
            assert json.loads(gzip.decompress(big.body))["pad"] == "x" * 4096
            plain_gz = await client.fetch(base + "/small", headers=hdrs, decompress_response=False, raise_error=False)
            assert "Content-Encoding" not in plain_gz.headers and plain_gz.body == b"plain"
            events = await client.fetch(base + "/events", headers=gz_hdrs, decompress_response=False, raise_error=False)
            assert "Content-Encoding" not in events.headers

            # 16 MiB request cap: a larger declared body is refused before any upstream contact.
            count = len(up.seen)
            port = int(base.rsplit(":", 1)[1])
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write((f"POST /upload HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nSec-Fetch-Site: same-origin\r\n"
                          f"Cookie: {cookie}\r\nContent-Length: {16 * 1024 * 1024 + 1}\r\n\r\n").encode())
            await writer.drain()
            status = await asyncio.wait_for(reader.readline(), _TIMEOUT)
            writer.close()
            assert status.split()[1] == b"413" and len(up.seen) == count

        # The browser Cookie never reaches AIStudio2API (covered with its session above); an upstream
        # that is down yields the legacy text with the transport error name.
        dead = SubPortProxySpec(name="code", port_offset=6, upstream_url="http://127.0.0.1:9", serve_offset=9)
        app = create_subport_proxy_app(config, dead, main_origin=_ORIGIN, auth=SessionAuth(config),
                                       code_owner=CodeOwnerService(tmp_path / "dead.json"))
        async with _serve(app, closer=close_subport_proxy_app) as (client, base, _):
            resp = await client.fetch(base + "/", headers={"Sec-Fetch-Site": "same-origin", "Cookie": _cookie(config)},
                                      raise_error=False)
            assert resp.code == 502 and resp.body.decode() == "上游未启动或不可达（ConnectError）\n"

    asyncio.run(run())


def test_host_header_gate_blocks_rebinding_before_loopback_identity(tmp_path: Path) -> None:
    """A loopback password-free request with a foreign Host never reaches an admin upstream."""
    env = _secret_file(tmp_path, "gw.env", f"ADMIN_PASSWORD={_ADMIN_PASSWORD}\n")
    docs = tmp_path / "docs"
    docs.mkdir()
    config = WorkspaceConfig(docs_root=docs, state_dir=tmp_path / "state", cache_dir=tmp_path / "cache",
                             allowed_origins={_ORIGIN}, require_password=False, cookie_secret="r" * 64,
                             bundle_settings={"control-panel": {"proxies": {
                                 "admin_sessions": {"gw": {"password": _dotenv_ref(env, "gw-password", "ADMIN_PASSWORD")}},
                             }}})
    up = _AdminUpstream("gw_admin")
    policy = SimpleNamespace(allowed_origins={"http://localhost:18858", "https://phone.example.invalid:18858"})
    assert _host_allowed("LOCALHOST:18858", "http", policy, serve_entrance=False)
    assert _host_allowed("phone.example.invalid:18858", "http", policy, serve_entrance=True)
    for host in ("phone.example.invalid:18858", "attacker.example:18858", "localhost:18859", "bad host"):
        assert not _host_allowed(host, "http", policy, serve_entrance=False)

    async def run() -> None:
        async with _proxy_stack(config, "gw", up.app()) as (client, base, _, _):
            hdrs = {**_SUBRESOURCE, "Sec-Fetch-Site": "same-origin"}
            local = await client.fetch(base + "/api/accounts", headers=hdrs, raise_error=False)
            assert local.code == 200 and len(up.logins) == 1
            port = base.rsplit(":", 1)[1]
            for host in (f"attacker.example:{port}", f"workspace.example.invalid:{port}"):
                rebind = await client.fetch(base + "/api/accounts", headers={**hdrs, "Host": host}, raise_error=False)
                assert rebind.code == 403 and rebind.body == b"forbidden\n"
            assert len(up.logins) == 1 and len(up.seen) == 1

    asyncio.run(run())


def test_owned_proxy_client_ignores_proxy_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A process-wide HTTP proxy variable cannot redirect server-held admin credentials."""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)
    config = _admin_config(tmp_path, "gw")
    up = _AdminUpstream("gw_admin")

    async def run() -> None:
        async with _proxy_stack(config, "gw", up.app()) as (client, base, _, _):
            resp = await _get(client, base + "/api/accounts", _cookie(config))
            assert resp.code == 200 and len(up.logins) == 1

    asyncio.run(run())


def test_proxy_diagnostics_ws_close_codes_basic_auth_login_redirect_and_origins(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """WORKSPACE_PROXY_LOG lines, 4403/4401 closes, Basic + cookie issue, login redirect, allowed_origins gate."""
    assert SubPortSettings().proxy_log_mode({}) == "off"
    assert SubPortSettings().proxy_log_mode({"WORKSPACE_PROXY_LOG": "all"}) == "all"
    assert SubPortSettings().proxy_log_mode({"WORKSPACE_PROXY_LOG": "1"}) == "key"
    assert SubPortSettings(proxy_log="off").proxy_log_mode({"WORKSPACE_PROXY_LOG": "all"}) == "off"
    req = SimpleNamespace(host="phone.example.invalid:18851", protocol="http")
    assert login_redirect_url(req, workspace_port=18850, serve_entrance=False) == \
        "http://phone.example.invalid:18850/login?next=%2F"
    assert login_redirect_url(req, workspace_port=18850, serve_entrance=True).startswith("https://")
    assert login_redirect_url(SimpleNamespace(host="[::1]:9", protocol="http"), workspace_port=18850,
                              serve_entrance=False) == "http://[::1]:18850/login?next=%2F"
    assert login_redirect_url(SimpleNamespace(host="bad host\r\n", protocol="http"), workspace_port=1,
                              serve_entrance=False) is None
    assert login_redirect_url(req, workspace_port=None, serve_entrance=False) is None

    salt, digest = hash_password("pw-test")
    docs = tmp_path / "docs"
    docs.mkdir()
    config = WorkspaceConfig(docs_root=docs, state_dir=tmp_path / "state", cache_dir=tmp_path / "cache",
                             allowed_origins={_ORIGIN}, require_password=True, cookie_secret="q" * 64,
                             password_salt=salt, password_hash=digest, public_port=18850,
                             bundle_settings={"control-panel": {"proxies": {"proxy_log": "key"}}})
    monkeypatch.setattr("mpworkspace.origins._cached_tailnet_name", lambda: "mac.tailnet.example")
    origins = trusted_origins(config)
    assert {"http://localhost:18851", "https://mac.tailnet.example:18850",
            "https://mac.tailnet.example:18851"} <= origins
    lines: list[str] = []
    monkeypatch.setattr(handlers, "_diag_write", lines.append)

    async def run() -> None:
        up = _ParityUpstream()
        async with _proxy_stack(config, "bifrost", up.app(), workspace_port=18850) as (
                client, base, ws_base, _):
            cookie = _cookie(config)
            ok = await client.fetch(base + "/a", headers={"Sec-Fetch-Site": "same-origin", "Cookie": cookie})
            assert ok.code == 200 and lines == []  # key mode skips authenticated subresources
            unauth = await client.fetch(base + "/a", headers={"Sec-Fetch-Site": "same-origin"}, raise_error=False)
            assert unauth.code == 401 and unauth.headers["WWW-Authenticate"] == 'Basic realm="Workspace"'
            assert unauth.body == b"Authentication required\n"
            assert lines and lines[-1].startswith("[proxy] GET /a from=127.0.0.1 dest=None auth=NO finished=")

            basic = "Basic " + base64.b64encode(b"workspace:pw-test").decode()
            good = await client.fetch(base + "/a", headers={"Sec-Fetch-Site": "same-origin", "Authorization": basic})
            assert good.code == 200 and "workspace_user=" in good.headers["Set-Cookie"]
            wrong = "Basic " + base64.b64encode(b"workspace:nope").decode()
            denied = await client.fetch(base + "/a", headers={"Sec-Fetch-Site": "same-origin", "Authorization": wrong},
                                        raise_error=False)
            assert denied.code == 401

            nav = await client.fetch(base + "/workspace", follow_redirects=False, raise_error=False,
                                     headers={"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "navigate",
                                              "Sec-Fetch-Dest": "iframe"})
            assert nav.code == 302 and nav.headers["Location"] == "http://127.0.0.1:18850/login?next=%2F"
            foreign_ref = await client.fetch(base + "/workspace", follow_redirects=False, raise_error=False,
                                             headers={"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "navigate",
                                                      "Sec-Fetch-Dest": "iframe", "Cookie": cookie,
                                                      "Referer": "https://other-peer.tailnet.example/evil"})
            assert foreign_ref.code == 403
            # Upstream must never receive workspace_user / workspace_signedout cookies (HTTP or WS).
            leaked_check = await client.fetch(
                base + "/a",
                headers={"Sec-Fetch-Site": "same-origin", "Cookie": f"{cookie}; upstream_pref=dark; workspace_signedout=1"},
            )
            assert leaked_check.code == 200
            seen_cookie = up.seen[-1]["headers"].get("cookie", "")
            assert seen_cookie == "upstream_pref=dark"
            blocked = await client.fetch(base + "/a", raise_error=False,
                                         headers={"Sec-Fetch-Site": "same-origin", "Cookie": cookie,
                                                  "Origin": "http://evil.example.invalid"})
            assert blocked.code == 403 and blocked.body == b"forbidden\n"
            sibling = await client.fetch(base + "/a", headers={"Sec-Fetch-Site": "same-origin", "Cookie": cookie,
                                                               "Origin": "http://localhost:18851"})
            assert sibling.code == 200

            assert await _ws_close_code(ws_base + "/ws", {"Cookie": cookie}) == 4403
            assert await _ws_close_code(ws_base + "/ws", {"Origin": _ORIGIN}) == 4401
            with pytest.raises(Exception) as bad_origin:
                await websocket_connect(HTTPRequest(ws_base + "/ws", headers={"Origin": "http://evil.example.invalid",
                                                                              "Cookie": cookie}))
            assert getattr(bad_origin.value, "code", None) == 403
            main_loopback = await websocket_connect(HTTPRequest(
                ws_base + "/ws", headers={"Origin": "http://127.0.0.1:18850", "Cookie": cookie}))
            await main_loopback.write_message("o")
            assert await asyncio.wait_for(main_loopback.read_message(), _TIMEOUT) == "echo:o"
            main_loopback.close()

    asyncio.run(run())


def test_cpa_proxy_forwards_delete_json_body_and_v8_management_auth(tmp_path: Path) -> None:
    """CPA sub-port proxy preserves JSON request bodies on DELETE and injects auth on /v8/management."""
    secret_file = tmp_path / "cpa.key"
    secret_file.write_text("cpa-mgmt-secret\n", encoding="utf-8")
    os.chmod(secret_file, 0o600)
    docs = tmp_path / "docs"
    docs.mkdir()
    config = WorkspaceConfig(
        docs_root=docs, state_dir=tmp_path / "state", cache_dir=tmp_path / "cache",
        allowed_origins={_ORIGIN}, require_password=False, cookie_secret="c" * 64,
        bundle_settings={
            "control-panel": {
                "proxies": {
                    "cpa_management_key": {"name": "cpa-key", "source": "plain_file", "location": str(secret_file)},
                }
            }
        },
    )
    seen: list[dict[str, Any]] = []

    class _DeleteEcho(web.RequestHandler):
        SUPPORTED_METHODS = ("DELETE",)

        def delete(self) -> None:
            seen.append({
                "path": self.request.path,
                "auth": self.request.headers.get("Authorization"),
                "body": self.request.body.decode("utf-8"),
            })
            self.set_header("Content-Type", "application/json")
            self.write(json.dumps({"status": "ok"}))

    async def run() -> None:
        async with _proxy_stack(config, "cpa", web.Application([(r"/.*", _DeleteEcho)])) as (client, base, _, _):
            payload = json.dumps({"names": ["codex-expired.json"]})
            req = HTTPRequest(
                base + "/v8/management/credentials",
                method="DELETE",
                headers={"Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"},
                body=payload,
                allow_nonstandard_methods=True,
            )
            resp = await client.fetch(req)
            assert resp.code == 200
            assert seen == [{
                "path": "/v8/management/credentials",
                "auth": "Bearer cpa-mgmt-secret",
                "body": payload,
            }]

    asyncio.run(run())


def test_subport_proxy_blocks_path_traversal_and_normalizes_header_rules(tmp_path: Path) -> None:
    """Path traversal must not trick prefix-scoped secret injection into leaking keys to other paths."""
    from mpworkspace.proxy.settings import HeaderInjection

    rule = HeaderInjection(header="Authorization", value_prefix="Bearer ", path_prefix="/v0/management")
    assert rule.applies("/v0/management/config") is True
    assert rule.applies("//v0/management/config") is True
    assert rule.applies("/./v0/management/config") is True
    assert rule.applies("/v0/management/../v1/models") is False
    assert rule.applies("/v0/management/%2e%2e/v1/models") is False
    assert rule.applies("/v0/management/%252e%252e/v1/models") is False

    env = _secret_file(tmp_path, "cpa.env", "CPA_MANAGEMENT_KEY=cpa-mgmt-secret\n")
    config = _config(tmp_path, {"cpa_management_key": _dotenv_ref(env, "cpa-key", "CPA_MANAGEMENT_KEY"), "cpa_auto_login": False})
    seen: list[dict[str, Any]] = []

    class _Echo(web.RequestHandler):
        def get(self) -> None:
            seen.append({"path": self.request.path, "auth": self.request.headers.get("Authorization")})
            self.write("ok")

    async def run() -> None:
        async with _proxy_stack(config, "cpa", web.Application([(r"/.*", _Echo)])) as (client, base, _, _):
            for bad_path in ("/v0/management/%2e%2e/v1/models", "/v0/management/..%2fv1/models"):
                resp = await _get(client, base + bad_path, _cookie(config), headers=_SUBRESOURCE)
                assert resp.code == 400, bad_path
            assert seen == []

    asyncio.run(run())
