"""WebApp declarations, validated listener planning, and /api/apps observations."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from io import StringIO
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
from pydantic import ValidationError
import pytest
from tornado import httputil, web, websocket
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
import websockets

from mpcore.credentials import CredentialBroker
from mpcore.http_guard import IngressPolicy
from mpcore.launchd import ServiceSpec
from mpcore.process import ProcessResult
from mpworkspace import __main__ as workspace_main, commands
from mpworkspace.admin_cli import run_serve_map
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig
from mpworkspace.control_panel import ControlPanelBundle
from mpworkspace.control_panel import apps as apps_panel
from mpworkspace.origins import TailnetIdentity, allowed_origins, public_ports
from mpworkspace.proxy.headers import _build_forwarded_headers, copy_response_headers
from mpworkspace.proxy.settings import all_subport_specs
from mpworkspace.serve_map import compute_serve_map
from mpworkspace.web_apps import WebAppSpec, WebAppsFile, WebAppsRegistry, validate_loopback_upstream


def _spec(**kwargs):
    return {"slug": "notes-app", "name": "Notes", "upstream_url": "http://127.0.0.1:19200", **kwargs}


def _write(path: Path, *apps) -> None:
    path.write_text(json.dumps({"schema_version": 1, "apps": apps}), encoding="utf-8")


def _config(tmp_path: Path, **kwargs) -> WorkspaceConfig:
    return WorkspaceConfig(docs_root=tmp_path, state_dir=tmp_path / "state", cache_dir=tmp_path / "cache", **kwargs)


@pytest.mark.parametrize("url", [
    "http://8.8.8.8/", "http://example.invalid/", "ftp://localhost/", "http://operator:secret@localhost/",
    "http://localhost/?", "https://[::1]/#", "http://127.0.0.2/", "http://127.1/", "http://localhost:0/",
    "http://127.0.0.1:65536/", "http://localhost./", "http://[::ffff:127.0.0.1]/", "http://127.0.0.1\\foo/",
])
def test_upstream_requires_exact_loopback_http(url):
    with pytest.raises(ValueError):
        validate_loopback_upstream(url)


def test_upstream_normalization_and_forbidden_ports():
    assert validate_loopback_upstream("http://LOCALHOST:19200/base/") == "http://localhost:19200/base"
    assert validate_loopback_upstream("https://[::1]:19443/") == "https://[::1]:19443"
    for url, port in [("http://127.0.0.1:8850", 8850), ("https://localhost/", 443), ("http://[::1]/", 80)]:
        with pytest.raises(ValueError, match="Workspace listener"):
            validate_loopback_upstream(url, forbidden_ports={port})


@pytest.mark.parametrize("overrides", [
    {"slug": "workspace"}, {"slug": "gwlogin"}, {"slug": "Upper"}, {"slug": "a" * 49}, {"name": ""},
    {"mount": "subport", "port_offset": 20}, {"mount": "subport", "port_offset": "20", "serve_offset": 21},
    {"mount": "subport", "port_offset": 20, "serve_offset": 0}, {"port_offset": 20}, {"serve_offset": 21},
    {"health_path": "relative"}, {"health_path": "/health/.."}, {"health_path": "/health\n"},
    {"strip_prefix": "true"}, {"pwa": 1}, {"stream_max_seconds": 0}, {"stream_max_seconds": float("inf")},
    {"unknown": True},
])
def test_app_rejects_invalid_declarations(overrides):
    with pytest.raises(ValidationError):
        WebAppSpec.model_validate(_spec(**overrides))


@pytest.mark.parametrize("asset", [
    "", "/sw.js", "../sw.js", "asset..js", "a\\b", "a\x00b", "a\x1fb", "a*", "a?b", "sw.js#", "index.HTML",
    "index.htm", "api", "api/status.png", "a/./b", "a//b", "%2e%2e/sw.js",
])
def test_public_asset_requires_exact_non_html_non_api_path(asset):
    with pytest.raises(ValidationError):
        WebAppSpec.model_validate(_spec(public_assets=[asset]))


def test_models_are_immutable_and_slugs_unique():
    good = WebAppsFile.model_validate({"apps": [_spec(public_assets=["manifest.webmanifest", "assets/icon.png"])]})
    assert good.apps[0].public_assets == ("manifest.webmanifest", "assets/icon.png")
    with pytest.raises(ValidationError, match="frozen"):
        good.apps[0].name = "Other"
    with pytest.raises(ValidationError, match="unique"):
        WebAppsFile.model_validate({"apps": [_spec(), _spec(mount="subport", port_offset=20, serve_offset=21)]})
    with pytest.raises(ValidationError):
        WebAppsFile.model_validate({"schema_version": True})


def test_registry_keeps_last_good_on_malformed_edits_and_reloads_replacement(tmp_path, caplog):
    path = tmp_path / "web-apps.yaml"
    registry = WebAppsRegistry(path)
    assert registry.reload_if_changed().apps == ()
    path.write_text("apps:\n  - slug: notes-app\n    name: Notes\n    upstream_url: http://localhost:19200\n", encoding="utf-8")
    good = registry.reload_if_changed()
    assert registry.get_path_app("notes-app") is good.apps[0]
    path.write_text("apps: [", encoding="utf-8")
    assert registry.reload_if_changed() is good
    assert registry.reload_if_changed() is good
    assert caplog.text.count("Keeping last good WebApp declarations") == 1
    _write(tmp_path / "replacement", _spec(name="Changed"))
    (tmp_path / "replacement").replace(path)
    assert registry.path_apps()[0].name == "Changed"
    path.unlink()
    assert registry.path_apps() == ()


def test_subport_metadata_and_serve_map_print(tmp_path, capsys):
    path = tmp_path / "web-apps.yaml"
    _write(path, _spec(mount="subport", port_offset=20, serve_offset=21))
    config = _config(tmp_path, bundle_settings_file=tmp_path / "bundles.yaml", public_port=8850)
    assert config.resolved_web_apps_path() == path
    registry = WebAppsRegistry(path, base_port=8850)
    assert registry.get_path_app("notes-app") is None
    assert registry.subport_apps()[0].slug == "notes-app"
    extra, = registry.to_subport_specs(8850)
    assert extra.loopback_only and extra.strip_authorization and not extra.forward_cookies
    mapping = compute_serve_map(8850, all_subport_specs((extra,)))[-1]
    assert (mapping.name, mapping.public_port, mapping.local_port) == ("notes-app", 8870, 8871)
    assert 8870 in public_ports(config) and 8871 not in public_ports(config)
    assert "https://device.example.invalid:8870" in allowed_origins(config, dns_name="device.example.invalid")
    assert run_serve_map(["--port", "8850", "--bundle-settings", str(config.bundle_settings_file)]) == 0
    assert "notes-app\thttps:8870\t-> http://127.0.0.1:8871" in capsys.readouterr().out


@pytest.mark.parametrize("port_offset,serve_offset", [(1, 20), (20, 3), (20, 20), (20, 4), (65000, 21)])
def test_subport_rejects_collisions_and_port_overflow(tmp_path, port_offset, serve_offset):
    path = tmp_path / "web-apps.yaml"
    _write(path, _spec(mount="subport", port_offset=port_offset, serve_offset=serve_offset))
    with pytest.raises(ValueError):
        WebAppsRegistry(path).to_subport_specs(8850)


def test_registry_rejects_recursion_including_custom_listener(tmp_path):
    path = tmp_path / "web-apps.yaml"
    custom = _spec(mount="subport", port_offset=20, serve_offset=21)
    for port in (8850, 8853, 8856, 8859, 8870, 8871):
        _write(path, custom, _spec(slug="other", upstream_url=f"http://localhost:{port}/"))
        with pytest.raises(ValueError):
            WebAppsRegistry(path, base_port=8850).reload_if_changed()


def test_shared_header_helpers_enforce_app_response_and_credential_policy():
    spec = WebAppSpec.model_validate(_spec()).proxy_spec()
    headers = _build_forwarded_headers(
        {"Authorization": "Bearer fixture", "Cookie": "workspace_user=fixture; theme=dark",
         "Tailscale-User-Login": "fixture@example.invalid", "X-App": "keep"},
        spec, CredentialBroker(), keep_cookie=True,
    )
    assert headers == {"Cookie": "theme=dark", "X-App": "keep", "Accept-Encoding": "identity"}

    class Output:
        def __init__(self):
            self.headers = httputil.HTTPHeaders()

        def set_header(self, key, value):
            self.headers[key] = value

        def add_header(self, key, value):
            self.headers.add(key, value)

    upstream = [("Location", "/login?q=1"), ("Service-Worker-Allowed", "/"),
                ("Service-Worker-Allowed", "//example.invalid/"), ("Set-Cookie", "workspace_user=fixture"),
                ("Set-Cookie", "workspace_signedout=fixture"), ("Set-Cookie", "theme=dark")]
    output = Output()
    copy_response_headers(output, upstream, set(), mount_prefix=spec.mount_prefix, strip_prefix=True)
    assert output.headers.get_list("Service-Worker-Allowed") == ["/apps/notes-app/"]
    assert output.headers["Location"] == "/apps/notes-app/login?q=1"
    assert output.headers.get_list("Set-Cookie") == ["theme=dark"]
    asset = Output()
    copy_response_headers(asset, upstream + [("Location", "//example.invalid/")], set(),
                          mount_prefix=spec.mount_prefix, strip_prefix=True, public_asset=True)
    assert "Set-Cookie" not in asset.headers
    assert asset.headers.get_list("Location")[-1] == "//example.invalid/"


@asynccontextmanager
async def _listener(app, sockets=None):
    sockets = sockets if sockets is not None else bind_sockets(0, address="127.0.0.1")
    port = sockets[0].getsockname()[1]
    server = HTTPServer(app)
    server.add_sockets(sockets)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.stop()
        await server.close_all_connections()


def test_directory_live_health_order_cache_and_hot_reload(tmp_path, monkeypatch):
    async def run():
        seen = Counter()
        concurrent = asyncio.Event()

        class Health(web.RequestHandler):
            async def get(self, slug):
                seen[slug] += 1
                if slug in ("ok", "down"):
                    if seen["ok"] and seen["down"]:
                        concurrent.set()
                    await asyncio.wait_for(concurrent.wait(), 1.0)
                self.set_status({"ok": 204, "down": 503, "redirect": 302}[slug])
                if slug == "redirect":
                    self.set_header("Location", "/health/down")
                self.finish()

        monkeypatch.setattr(apps_panel, "cached_tailnet_identity", lambda: TailnetIdentity("device.example.invalid"))
        async with _listener(web.Application([(r"/health/(\w+)/?", Health)])) as upstream:
            path = tmp_path / "web-apps.yaml"
            ok = _spec(upstream_url=upstream, health_path="/health/ok")
            down = _spec(slug="other", upstream_url=upstream, health_path="/health/down",
                         mount="subport", port_offset=20, serve_offset=21, pwa=False)
            _write(path, ok, down)
            sockets = bind_sockets(0, address="127.0.0.1")
            port = sockets[0].getsockname()[1]
            config = _config(tmp_path, web_apps_file=path, public_port=port, require_password=True)
            bundle = ControlPanelBundle.from_workspace_config(config)
            app = create_workspace_app(config, bundles=(bundle,))
            app.settings["workspace_proxy_upstreams"] = {
                "bifrost": upstream + "/health/redirect", "code": "http://invalid.example",
            }
            try:
                async with _listener(app, sockets) as base, httpx.AsyncClient(trust_env=False) as client:
                    denied = await client.get(base + "/api/apps")
                    assert denied.status_code == 401
                    auth = app.settings["workspace_auth"]
                    client.cookies.set(auth.cookie_name, auth.issue_cookie_value())
                    first = (await client.get(base + "/api/apps/")).json()
                    assert first.keys() == {"tailnet_dns", "public_port", "apps"}
                    assert first["tailnet_dns"] == "device.example.invalid" and first["public_port"] == port
                    assert [row["slug"] for row in first["apps"]] == ["notes-app", "other", "workspace", "bifrost", "code"]
                    path_app, subport, main, bifrost, code = first["apps"]
                    assert bifrost["health"]["status_code"] == 302
                    assert path_app.keys() == {"slug", "name", "description", "mount", "builtin", "relative_url",
                                               "local_url", "tailscale_url", "pwa", "health"}
                    assert path_app["local_url"] == base + "/apps/notes-app/"
                    assert path_app["tailscale_url"] == f"https://device.example.invalid:{port}/apps/notes-app/"
                    assert path_app["health"]["state"] == "ok" and path_app["health"]["status_code"] == 204
                    assert subport["relative_url"] is None and subport["local_url"] == f"http://127.0.0.1:{port + 20}/"
                    assert subport["health"]["state"] == "down" and subport["health"]["status_code"] == 503
                    assert main["mount"] == "main" and main["health"] == {"state": "ok", "status_code": 200, "ms": 0, "detail": ""}
                    assert code["name"] == "code-server" and code["health"]["state"] == "unknown"
                    assert (await client.get(base + "/api/apps")).json() == first
                    assert seen["ok"] == seen["down"] == 1
                    await client.get(base + "/api/apps?fresh=1")
                    assert seen["ok"] == seen["down"] == 2
                    _write(path, {**ok, "slug": "reloaded"})
                    changed = (await client.get(base + "/api/apps")).json()
                    assert changed["apps"][0]["relative_url"] == "/apps/reloaded/"
                    assert len(changed["apps"]) == 4 and seen["ok"] == 3
            finally:
                await app.settings["workspace_app_proxy_client"].aclose()
                close_workspace_app(app)

    asyncio.run(run())


@asynccontextmanager
async def _workspace_listener(tmp_path, *apps, **config_options):
    path = tmp_path / "web-apps.yaml"
    _write(path, *apps)
    sockets = bind_sockets(0, address="127.0.0.1")
    port = sockets[0].getsockname()[1]
    try:
        app = create_workspace_app(
            _config(tmp_path, web_apps_file=path, public_port=port, require_password=True, **config_options),
        )
        try:
            async with _listener(app, sockets) as base, httpx.AsyncClient(trust_env=False, timeout=3) as client:
                yield base, app, client
        finally:
            await app.settings["workspace_app_proxy_client"].aclose()
            close_workspace_app(app)
    finally:
        for sock in sockets:
            sock.close()


def _session_cookie(app):
    auth = app.settings["workspace_auth"]
    return f"{auth.cookie_name}={auth.issue_cookie_value()}"


class _InspectUpstream(web.RequestHandler):
    def get(self, path):
        headers = {name.lower(): value for name, value in self.request.headers.get_all()}
        if path.endswith("/seed"):
            self.set_status(302)
            self.set_header("Location", "/private?q=1")
            self.set_header("Service-Worker-Allowed", "/")
            self.add_header("Set-Cookie", "workspace_user=upstream; Path=/")
            self.add_header("Set-Cookie", "workspace_signedout=upstream; Path=/")
            self.add_header("Set-Cookie", "upstream=secret; Path=/")
        self.write({"uri": self.request.uri, "headers": headers})


def test_path_apps_gate_before_lookup_and_relay_without_storing_cookies(tmp_path):
    async def run():
        async with _listener(web.Application([(r"(/.*)", _InspectUpstream)])) as upstream, _workspace_listener(
            tmp_path,
            _spec(slug="demo", upstream_url=upstream + "/base", forward_cookies=True),
            _spec(slug="retained", upstream_url=upstream + "/base", strip_prefix=False),
            _spec(slug="sibling", upstream_url=upstream + "/base", forward_cookies=True),
        ) as (base, app, client):
            for path in ("/apps/demo", "/apps/unknown", "/apps/unknown/"):
                assert (await client.get(base + path)).status_code == 401
                nav = await client.get(base + path + "?q=1", headers={"Sec-Fetch-Mode": "navigate"})
                assert nav.status_code == 302
                login = urlsplit(nav.headers["Location"])
                assert login.path == "/login" and parse_qs(login.query) == {"next": [path + "?q=1"]}
                assert (await client.get(base + path, headers={"Host": "foreign.invalid"})).status_code == 403
                assert (await client.post(base + path, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403

            auth = {"Cookie": _session_cookie(app)}
            assert (await client.get(base + "/apps/unknown/", headers=auth)).status_code == 404
            bare = await client.get(base + "/apps/demo?q=1%2F2", headers=auth)
            assert (bare.status_code, bare.headers["Location"]) == (308, "/apps/demo/?q=1%2F2")
            assert (await client.get(base + bare.headers["Location"], headers=auth)).json()["uri"] == "/base/?q=1%2F2"

            seed = await client.get(base + "/apps/demo/seed", headers={
                "Cookie": auth["Cookie"] + "; theme=dark", "Authorization": "Bearer sample",
                "Tailscale-User-Login": "fixture@example.invalid", "Tailscale-User-Name": "Fixture",
                "X-Forwarded-For": "192.0.2.10", "X-Forwarded-Host": "foreign.invalid", "X-App": "keep",
            })
            assert seed.status_code == 302 and seed.headers["Location"] == "/apps/demo/private?q=1"
            assert seed.headers["Service-Worker-Allowed"] == "/apps/demo/"
            assert seed.headers["Content-Security-Policy"] == "frame-ancestors 'self'"
            assert seed.headers.get_list("Set-Cookie") == ["upstream=secret; Path=/"]
            observed = seed.json()["headers"]
            assert observed["cookie"] == "theme=dark" and observed["x-app"] == "keep"
            assert not {"authorization", "tailscale-user-login", "tailscale-user-name", "x-forwarded-for",
                        "x-forwarded-host"} & observed.keys()

            # Explicit per-request browser headers exclude the downstream client's own cookie jar.
            for slug in ("demo", "sibling"):
                response = await client.get(base + f"/apps/{slug}/probe", headers=auth)
                assert response.json()["uri"] == "/base/probe"
                assert "cookie" not in response.json()["headers"]
            assert not list(app.settings["workspace_app_proxy_client"].cookies.jar)
            retained = await client.get(base + "/apps/retained/seed", headers={"Cookie": auth["Cookie"] + "; theme=dark"})
            assert retained.json()["uri"] == "/base/apps/retained/seed"
            assert "cookie" not in retained.json()["headers"]
            assert retained.headers["Location"] == "/private?q=1"
            assert retained.headers["Service-Worker-Allowed"] == "/apps/retained/"

    asyncio.run(run())


def test_public_assets_require_exact_safe_get_or_head_and_refuse_html(tmp_path):
    async def run():
        seen = []

        class Assets(web.RequestHandler):
            def get(self, path):
                seen.append((self.request.method, self.request.path, self.request.headers))
                types = {"sw.js": "application/javascript", "fallback.js": "text/html; charset=utf-8",
                         "fallback-x.js": "application/xhtml+xml; charset=utf-8"}
                self.set_header("Content-Type", types.get(path, "application/octet-stream"))
                self.set_header("Service-Worker-Allowed", "/")
                self.add_header("Set-Cookie", "theme=dark")
                self.finish("fixture asset")

            head = post = get

        public = ["sw.js", "fallback.js", "fallback-x.js"]
        async with _listener(web.Application([(r"/(.*)", Assets)])) as upstream, _workspace_listener(
            tmp_path, _spec(upstream_url=upstream, public_assets=public, forward_cookies=True),
        ) as (base, app, client):
            path = base + "/apps/notes-app/"
            for method in ("GET", "HEAD"):
                res = await client.request(method, path + "sw.js?v=2", headers={
                    "Authorization": "Bearer fixture", "Cookie": "theme=sent", "Tailscale-User-Login": "fixture",
                })
                assert (res.status_code, res.text) == (200, "fixture asset" if method == "GET" else "")
                assert res.headers["Service-Worker-Allowed"] == "/apps/notes-app/"
                assert "Set-Cookie" not in res.headers
            assert [(method, asset) for method, asset, _ in seen] == [("GET", "/sw.js"), ("HEAD", "/sw.js")]
            assert all(not {"Authorization", "Cookie", "Tailscale-User-Login"} & headers.keys() for _, _, headers in seen)
            assert (await client.post(path + "sw.js", content="denied")).status_code == 401
            assert (await client.get(path + "sw.js/other")).status_code == 401
            traversal = path + "data/%2e%2e/sw.js"
            assert (await client.get(traversal)).status_code == 401
            assert (await client.get(traversal, headers={"Cookie": _session_cookie(app)})).status_code == 400
            assert (await client.get(path + "sw.js", headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
            assert len(seen) == 2
            for asset in ("fallback.js", "fallback-x.js"):
                res = await client.get(path + asset)
                assert (res.status_code, res.text) == (404, "not found\n")
                assert "Set-Cookie" not in res.headers and "Service-Worker-Allowed" not in res.headers
            assert [asset for _, asset, _ in seen[2:]] == ["/fallback.js", "/fallback-x.js"]

    asyncio.run(run())


def test_app_sse_switches_deadlines_only_after_successful_headers_and_cancels_on_disconnect(tmp_path):
    async def run():
        request_timeout = 0.25
        allow_next_event = asyncio.Event()
        closed = {name: asyncio.Event() for name in ("events", "cap", "slow-header", "slow-body", "failed-sse")}

        class Stream(web.RequestHandler):
            async def get(self, name):
                if name == "slow-header":
                    await closed[name].wait()
                    return
                if name == "failed-sse":
                    self.set_status(503)
                self.set_header("Content-Type", "application/octet-stream" if name == "slow-body"
                                else "Text/Event-Stream; charset=utf-8")
                self.write(b"data: first\n\n")
                await self.flush()
                if name == "events":
                    await allow_next_event.wait()
                    self.write(b"data: second\n\n")
                    await self.flush()
                await closed[name].wait()

            def on_connection_close(self):
                closed[self.path_args[0]].set()
                super().on_connection_close()

        async with _listener(web.Application([(r"/(.*)", Stream)])) as upstream, _workspace_listener(
            tmp_path, _spec(upstream_url=upstream), _spec(slug="capped", upstream_url=upstream, stream_max_seconds=0.65),
            bundle_settings={"control-panel": {"proxies": {"request_timeout_s": request_timeout}}},
        ) as (base, app, client):
            auth = {"Cookie": _session_cookie(app), "Accept": "*/*"}
            mount = base + "/apps/notes-app/"
            try:
                async with client.stream("GET", mount + "events", headers=auth) as response:
                    assert response.status_code == 200
                    assert response.headers["Cache-Control"] == "no-store"
                    assert response.headers["X-Accel-Buffering"] == "no"
                    frames = response.aiter_raw()
                    assert await anext(frames) == b"data: first\n\n"
                    await asyncio.sleep(request_timeout * 1.5)
                    assert not closed["events"].is_set()
                    allow_next_event.set()
                    assert await anext(frames) == b"data: second\n\n"
            finally:
                allow_next_event.set()
            await asyncio.wait_for(closed["events"].wait(), timeout=2)

            cap = await client.get(base + "/apps/capped/cap", headers=auth)
            assert (cap.status_code, cap.content) == (200, b"data: first\n\n")
            await asyncio.wait_for(closed["cap"].wait(), timeout=2)

            assert (await client.get(mount + "slow-header", headers=auth)).status_code == 502
            await asyncio.wait_for(closed["slow-header"].wait(), timeout=2)
            for route, status in (("slow-body", 200), ("failed-sse", 503)):
                response = await client.get(mount + route, headers=auth)
                assert (response.status_code, response.content) == (status, b"data: first\n\n")
                assert "X-Accel-Buffering" not in response.headers
                await asyncio.wait_for(closed[route].wait(), timeout=2)

    asyncio.run(run())


def test_app_websocket_echo_live_origin_and_auth_gates_and_cross_origin_redirect(tmp_path):
    async def run():
        seen = []
        redirect_connections = []

        class Echo(websocket.WebSocketHandler):
            def open(self):
                seen.append((self.request.uri, dict(self.request.headers)))
                self.write_message("ready")

            def on_message(self, message):
                self.write_message(message, binary=isinstance(message, bytes))

        class OtherOrigin(websocket.WebSocketHandler):
            def open(self):
                redirect_connections.append(self.request.host)
                self.write_message("redirect destination")

        async with _listener(web.Application([(r"/target", OtherOrigin)])) as other:
            # A real 302 to a different host and port, but never to a non-test network service.
            redirect_target = f"ws://localhost:{urlsplit(other).port}/target"

            class Redirect(web.RequestHandler):
                def get(self):
                    self.redirect(redirect_target)

            async with _listener(web.Application([(r"/redirect", Redirect), (r"/.*", Echo)])) as upstream, _workspace_listener(
                tmp_path, _spec(upstream_url=upstream, forward_cookies=True),
                _spec(slug="no-cookies", upstream_url=upstream, strip_prefix=False),
            ) as (base, app, _):
                def connect(path, *, origin=None, headers=None):
                    return websockets.connect(base.replace("http://", "ws://") + path, origin=origin,
                                              additional_headers=headers, proxy=None, open_timeout=2, close_timeout=2)

                async def closed(path, code, *, origin=None, headers=None):
                    async with connect(path, origin=origin, headers=headers) as ws:
                        with pytest.raises(websockets.ConnectionClosed) as exc:
                            await asyncio.wait_for(ws.recv(), timeout=2)
                        assert exc.value.rcvd is not None and exc.value.rcvd.code == code

                auth = {"Cookie": _session_cookie(app) + "; theme=dark", "Authorization": "Bearer fixture",
                        "Tailscale-User-Login": "fixture", "X-Forwarded-For": "192.0.2.10"}
                mount = "/apps/notes-app"
                for path in (mount + "/echo", "/apps/unknown/echo"):
                    await closed(path, 4403, headers=auth)
                    await closed(path, 4403, origin="https://foreign.invalid", headers={**auth, "Sec-Fetch-Site": "same-origin"})
                    await closed(path, 4401, origin=base)
                await closed("/apps/unknown/echo", 4404, origin=base, headers=auth)
                assert not seen
                # A policy installed after construction must be read by subsequent upgrades.
                trusted = "https://trusted.example.invalid"
                await closed(mount + "/echo", 4403, origin=trusted, headers=auth)
                app.settings["workspace_ingress"] = IngressPolicy(allowed_origins={trusted})
                async with connect(mount + "/echo?q=1", origin=trusted, headers=auth) as ws:
                    assert await asyncio.wait_for(ws.recv(), timeout=2) == "ready"
                    for value in ("hello", b"binary"):
                        await ws.send(value)
                        assert await asyncio.wait_for(ws.recv(), timeout=2) == value
                async with connect("/apps/no-cookies/echo", origin=base, headers=auth) as ws:
                    assert await asyncio.wait_for(ws.recv(), timeout=2) == "ready"
                assert [uri for uri, _ in seen] == ["/echo?q=1", "/apps/no-cookies/echo"]
                assert seen[0][1]["Cookie"] == "theme=dark" and "Cookie" not in seen[1][1]
                for _, headers in seen:
                    assert not {"Origin", "Authorization", "Tailscale-User-Login", "X-Forwarded-For"} & headers.keys()

                await closed(mount + "/redirect", 4502, origin=base, headers=auth)
                assert not redirect_connections
                # Control: the same redirect works without the proxy's endpoint pin.
                async with websockets.connect(upstream.replace("http://", "ws://") + "/redirect", proxy=None) as socket:
                    assert await asyncio.wait_for(socket.recv(), timeout=2) == "redirect destination"
                assert redirect_connections == [f"localhost:{urlsplit(other).port}"]

    asyncio.run(run())


def test_run_server_binds_custom_subport_and_serve_entrance_and_closes_clients(tmp_path, monkeypatch):
    async def run():
        ready = asyncio.Event()
        stop = asyncio.Event()
        announcements = {}
        created = []
        create = workspace_main.create_workspace_app

        def create_recorded(*args, **kwargs):
            app = create(*args, **kwargs)
            created.append(app)
            return app

        def listening(label, host, port):
            announcements[label] = (host, port)
            ready.set()

        monkeypatch.setattr(workspace_main, "create_workspace_app", create_recorded)
        async with _listener(web.Application([(r"(/.*)", _InspectUpstream)])) as upstream:
            path = tmp_path / "web-apps.yaml"
            _write(path, _spec(upstream_url=upstream, mount="subport", port_offset=20, serve_offset=21,
                               forward_cookies=True, public_assets=["probe"]))
            task = asyncio.create_task(workspace_main.run_server(
                _config(tmp_path, web_apps_file=path, require_password=True), use_pty=False, enable_proxies=True,
                stop_event=stop, on_listening=listening,
            ))
            try:
                await asyncio.wait_for(ready.wait(), timeout=2)
                host, main_port = announcements["listening"]
                base = f"http://{host}:{main_port}"
                host, port = announcements["proxy-notes-app"]
                entrance_host, entrance_port = announcements["proxy-notes-app-serve"]
                assert host == entrance_host == "127.0.0.1" and port != entrance_port
                proxy = f"http://{host}:{port}"
                entrance = f"http://{entrance_host}:{entrance_port}"
                async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
                    assert (await client.get(base + "/apps/notes-app/")).status_code == 401
                    auth = {"Cookie": _session_cookie(created[0])}
                    assert (await client.get(base + "/apps/notes-app/", headers=auth)).status_code == 404
                    seed = await client.get(proxy + "/seed", headers=auth)
                    assert seed.status_code == 302 and seed.headers["Location"] == "/private?q=1"
                    assert seed.headers.get_list("Set-Cookie") == ["upstream=secret; Path=/"]
                    followup = await client.get(proxy + "/private", headers=auth)
                    assert (followup.status_code, followup.json()["uri"]) == (200, "/private")
                    assert "cookie" not in followup.json()["headers"]
                    assert (await client.get(entrance + "/private", headers=auth)).status_code == 401
                    served = await client.get(entrance + "/private", headers={**auth, "Tailscale-User-Login": "fixture"})
                    assert served.status_code == 200 and "tailscale-user-login" not in served.json()["headers"]
                    assert (await client.get(proxy + "/probe", headers={"Cookie": ""})).status_code == 200
            finally:
                stop.set()
                result = await asyncio.wait_for(task, timeout=5)
            assert result == main_port
            assert len(created) == 1 and created[0].settings["workspace_app_proxy_client"].is_closed

    asyncio.run(run())


def test_run_server_closes_shared_proxy_client_once_on_startup_error(tmp_path, monkeypatch):
    async def run():
        close_calls = []
        create = workspace_main.create_workspace_app

        def create_recorded(*args, **kwargs):
            app = create(*args, **kwargs)
            client = app.settings["workspace_app_proxy_client"]
            aclose = client.aclose

            async def close_recorded():
                close_calls.append(client)
                await aclose()

            monkeypatch.setattr(client, "aclose", close_recorded)
            return app

        async def fail_start(*args, **kwargs):
            assert len(kwargs["extra_specs"]) == 1
            raise RuntimeError("test listener setup failure")

        monkeypatch.setattr(workspace_main, "create_workspace_app", create_recorded)
        monkeypatch.setattr(workspace_main, "start_subport_proxies", fail_start)
        path = tmp_path / "web-apps.yaml"
        _write(path, _spec(mount="subport", port_offset=20, serve_offset=21))
        with pytest.raises(RuntimeError, match="test listener setup failure"):
            await workspace_main.run_server(_config(tmp_path, web_apps_file=path), use_pty=False, enable_proxies=True)
        assert len(close_calls) == 1 and close_calls[0].is_closed

    asyncio.run(run())


def test_run_server_rejects_nondefault_serve_entrance_as_upstream(tmp_path, monkeypatch):
    async def run():
        path = tmp_path / "web-apps.yaml"
        bind = workspace_main.bind_sockets

        def bind_main(*args, **kwargs):
            sockets = bind(*args, **kwargs)
            port = sockets[0].getsockname()[1]
            _write(path, _spec(upstream_url=f"http://localhost:{port + 19}"))
            return sockets

        monkeypatch.setattr(workspace_main, "bind_sockets", bind_main)
        with pytest.raises(ValueError, match="Invalid WebApp declarations"):
            await workspace_main.run_server(
                _config(tmp_path, web_apps_file=path), use_pty=False, serve_offset=19, enable_proxies=True,
            )

    asyncio.run(run())


def test_workspace_serve_applies_custom_mapping(tmp_path):
    path = tmp_path / "web-apps.yaml"
    _write(path, _spec(mount="subport", port_offset=20, serve_offset=21))
    service = ServiceSpec(
        label="org.example.workspace-test",
        program_arguments=["/usr/bin/python3", "-m", "mpworkspace", "--port=18850", "--enable-proxies",
                           f"--web-apps-file={path}"],
    )
    calls = []
    output = StringIO()

    def run(argv):
        calls.append(list(argv))
        return ProcessResult(argv=list(argv), stdout=b"", stderr=b"", timed_out=False, duration_ms=0, returncode=0)

    assert commands._serve(service, ["/test/tailscale"], run, output) == 0
    assert calls[-1] == ["/test/tailscale", "serve", "--bg", "--https=18870", "http://127.0.0.1:18871"]
    assert len(calls) == 8 and "8/8 HTTPS mappings in place" in output.getvalue()
