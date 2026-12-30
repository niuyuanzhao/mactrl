"""Isolated tests for Wave 7a-1 workspace parity: sub-port proxy, code takeover, tmux ops, selection bridge, control panel."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import gzip
import hashlib
import hmac
import math
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import sys
import time
from urllib.parse import urlencode

import pytest
from tornado import web, websocket
from tornado.httpclient import AsyncHTTPClient, HTTPRequest
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
from tornado.websocket import websocket_connect

from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.process import ProcessResult
from mpcore.watch import SseEvent, SseFramer, SseParser
from mpworkspace.__main__ import (
    _build_terminal_service,
    build_arg_parser,
    load_optional_bundles,
    parse_subport_upstreams,
    run_server,
)
from mpworkspace.app import BaseHandler, close_workspace_app, create_workspace_app
from mpworkspace.auth import SessionAuth
from mpworkspace.bundles import validate_bundle_routes
from mpworkspace.config import WorkspaceConfig, hash_password
from mpworkspace.proxy import (
    CodeOwnerService,
    SubPortProxySpec,
    _build_forwarded_headers,
    _connection_tokens,
    close_subport_proxy_app,
    create_subport_proxy_app,
    default_subport_specs,
)
from mpworkspace.pty_bridge import PtyTerminalService, build_tmux_attach_argv
from mpworkspace.terminal import TerminalService
from mpworkspace.tmux_ops import USER971_SEQ, USER972_SEQ, NativeSelectionBridge, TmuxWorkspaceOps

_ORIGIN = "https://workspace.example.invalid"
_FETCH = {"Sec-Fetch-Site": "same-origin"}
_TIMEOUT = 5.0
_PASSWORD = "wave7-test-passphrase"


def _make_config(tmp_path: Path, *, require_password: bool = False) -> WorkspaceConfig:
    docs = tmp_path / "docs"
    docs.mkdir(exist_ok=True)
    kwargs: dict = {}
    if require_password:
        salt, digest = hash_password(_PASSWORD)
        kwargs = {
            "require_password": True,
            "password_salt": salt,
            "password_hash": digest,
            "cookie_secret": "w" * 64,
        }
    return WorkspaceConfig(
        docs_root=docs,
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        allowed_origins={_ORIGIN},
        tmux_socket=f"wave7-{tmp_path.name}",
        **kwargs,
    )


def _proc_ok(argv, stdout: bytes = b"", stderr: bytes = b"") -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=0, stdout=stdout, stderr=stderr, timed_out=False, duration_ms=1.0)


@asynccontextmanager
async def _serve_http_app(app: web.Application, *, closer=None):
    sockets = bind_sockets(0, address="127.0.0.1")
    server = HTTPServer(app)
    server.add_sockets(sockets)
    port = sockets[0].getsockname()[1]
    http = AsyncHTTPClient(force_instance=True)
    try:
        yield http, f"http://127.0.0.1:{port}", f"ws://127.0.0.1:{port}", port
    finally:
        server.stop()
        try:
            await asyncio.wait_for(server.close_all_connections(), _TIMEOUT)
        finally:
            http.close()
            if closer is not None:
                res = closer(app)
                if asyncio.iscoroutine(res):
                    await res


def test_default_subport_specs_and_code_owner_handover_lifecycle(tmp_path: Path) -> None:
    """Verify canonical sub-port offsets and CodeOwnerService claim/handover/release/waiter state machine."""
    specs = {s.name: s for s in default_subport_specs({"code": "http://127.0.0.1:29100"})}
    assert set(specs.keys()) == {"bifrost", "cpa", "code", "a2a", "gw", "gwlogin"}
    assert (specs["bifrost"].port_offset, specs["bifrost"].serve_offset, specs["bifrost"].embed_only) == (1, 4, False)
    assert (specs["cpa"].port_offset, specs["cpa"].serve_offset, specs["cpa"].embed_only) == (2, 5, True)
    assert (specs["code"].port_offset, specs["code"].serve_offset, specs["code"].embed_only) == (6, 9, False)
    assert specs["code"].upstream_url == "http://127.0.0.1:29100"
    assert (specs["a2a"].port_offset, specs["a2a"].serve_offset, specs["a2a"].embed_only) == (7, 10, True)
    assert (specs["gw"].port_offset, specs["gw"].serve_offset, specs["gw"].embed_only) == (8, 11, True)
    assert (specs["gwlogin"].port_offset, specs["gwlogin"].serve_offset, specs["gwlogin"].embed_only) == (12, 13, True)

    now = [100.0]
    state_path = tmp_path / "code-owner.json"
    svc = CodeOwnerService(state_path, clock=lambda: now[0])

    # Validation checks: bad instance ID, bad db prefix, >2 MiB payload.
    with pytest.raises(ValueError):
        svc.claim("BAD_ID!")
    with pytest.raises(ValueError):
        svc.claim("short")

    claim1 = svc.claim("inst0001")
    assert claim1["owner"] == "inst0001"
    assert svc.is_owner("inst0001") is True
    assert svc.is_owner("inst0002") is False
    assert (os.lstat(state_path).st_mode & 0o777) == 0o600

    with pytest.raises(ValueError):
        svc.save_state("inst0001", {"db": "wrong-prefix", "items": []})
    with pytest.raises(ValueError):
        svc.save_state("inst0001", {"db": "vscode-web-state-db-1", "blob": "x" * (2 * 1024 * 1024 + 10)})

    assert svc.save_state("inst0001", {"db": "vscode-web-state-db-1", "layout": "split"}) is True
    assert svc.save_state("inst0002", {"db": "vscode-web-state-db-1", "layout": "rogue"}) is False

    # Takeover by inst0002 opens bounded handover window for inst0001's final state.
    evicted: list[str] = []
    claim2 = svc.claim("inst0002", on_evict=lambda g: evicted.append(g.holder_id))
    assert evicted == ["inst0001"]
    assert claim2["evicted"] == "inst0001"
    assert claim2["fast_release"] is False
    assert svc.is_owner("inst0002") is True
    assert svc.is_owner("inst0001") is False
    assert svc.accepts_state("inst0001") is True
    assert svc.save_state("inst0001", {"db": "vscode-web-state-db-1", "layout": "final-handover"}) is True
    # Handover window closes once final state arrives.
    assert svc.accepts_state("inst0001") is False
    assert svc.save_state("inst0001", {"db": "vscode-web-state-db-1", "layout": "late"}) is False

    # Explicit mark_released enables fast-path successor claim without clearing ownership (legacy rule).
    svc.mark_released("inst0002")
    assert svc.owner() == "inst0002"
    now[0] += 5.0
    claim3 = svc.claim("inst0003")
    assert claim3["owner"] == "inst0003"
    assert claim3["state"]["layout"] == "final-handover"

    # Reload from disk recovers persisted owner and snapshot.
    reloaded = CodeOwnerService(state_path, clock=lambda: now[0])
    assert reloaded.owner() == "inst0003"
    assert reloaded.snapshot()["db"] == "vscode-web-state-db-1"

    # Async waiter wakes immediately when displaced.
    async def _check_waiter() -> None:
        wait_task = asyncio.create_task(svc.wait_for_owner_change("inst0003", timeout_s=5.0))
        await asyncio.sleep(0.02)
        svc.claim("inst0004")
        changed = await asyncio.wait_for(wait_task, _TIMEOUT)
        assert changed is True
        assert svc.is_owner("inst0003") is False

    asyncio.run(_check_waiter())


def test_subport_proxy_http_sse_ws_embed_only_and_code_4409_eviction(tmp_path: Path) -> None:
    """Real loopback sub-port proxy forwards HTTP/SSE/WS, strips headers, enforces embed_only & 4409."""
    config = _make_config(tmp_path, require_password=True)
    secret_file = tmp_path / "upstream.token"
    secret_file.write_text("injected-upstream-token", encoding="utf-8")
    os.chmod(secret_file, 0o600)

    received_ws_queries: list[str] = []
    received_http_headers: list[dict[str, str]] = []
    sse_release = asyncio.Event()

    class _UpstreamHttp(web.RequestHandler):
        async def get(self, subpath: str) -> None:
            received_http_headers.append(dict(self.request.headers))
            if subpath == "sse":
                self.set_header("Content-Type", "text/event-stream; charset=UTF-8")
                self.set_header("X-Frame-Options", "DENY")
                self.write(SseFramer.encode(SseEvent(event="tick", data="first")))
                await self.flush()
                await asyncio.wait_for(sse_release.wait(), timeout=3.0)
                self.write(SseFramer.encode(SseEvent(event="tick", data="second")))
                await self.flush()
                self.finish()
                return
            self.set_header("X-Frame-Options", "DENY")
            self.set_header("Content-Security-Policy", "default-src 'none'")
            self.write({"path": subpath, "query": self.request.query, "auth": self.request.headers.get("Authorization")})

    class _UpstreamWs(websocket.WebSocketHandler):
        def check_origin(self, origin: str) -> bool:
            return True

        def open(self, subpath: str) -> None:
            received_ws_queries.append(self.request.query)

        async def on_message(self, message: str | bytes) -> None:
            await self.write_message(f"echo:{message}" if isinstance(message, str) else b"bin:" + message, binary=isinstance(message, bytes))

    async def run() -> None:
        upstream_app = web.Application([
            (r"/ws/(.*)", _UpstreamWs),
            (r"/(.*)", _UpstreamHttp),
        ])
        code_owner = CodeOwnerService(config.state_dir / "code-owner.json")
        main_app = create_workspace_app(config, code_owner=code_owner)

        async with _serve_http_app(upstream_app) as (_, up_base, _, _), _serve_http_app(
            main_app, closer=close_workspace_app
        ) as (main_http, main_base, _, _):
            # Authenticate on main workspace and verify main denies same-site iframe while proxy allows it.
            main_same_site = await main_http.fetch(
                main_base + "/api/code/owner",
                headers={"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"},
                raise_error=False,
            )
            assert main_same_site.code == 403

            login = await main_http.fetch(
                main_base + "/login",
                method="POST",
                body=urlencode({"username": "workspace", "password": _PASSWORD, "next": "/"}).encode(),
                headers={**_FETCH, "Content-Type": "application/x-www-form-urlencoded"},
                follow_redirects=False,
                raise_error=False,
            )
            assert login.code == 302
            cookie = SimpleCookie(login.headers["Set-Cookie"])["workspace_user"].value
            auth_cookie = f"workspace_user={cookie}"

            code_spec = SubPortProxySpec(
                name="code",
                port_offset=6,
                upstream_url=up_base,
                embed_only=False,
                serve_offset=9,
                header_inject_secret_ref=SecretRef(
                    name="code-upstream",
                    source="plain_file",
                    location=str(secret_file),
                    require_mode_0600=True,
                ),
            )
            cpa_spec = SubPortProxySpec(name="cpa", port_offset=2, upstream_url=up_base, embed_only=True, serve_offset=5)
            code_proxy_app = create_subport_proxy_app(
                config,
                code_spec,
                code_owner=code_owner,
                main_origin=_ORIGIN,
                auth=SessionAuth(config),
            )
            cpa_proxy_app = create_subport_proxy_app(
                config,
                cpa_spec,
                main_origin=_ORIGIN,
                auth=SessionAuth(config),
            )

            async with _serve_http_app(code_proxy_app, closer=close_subport_proxy_app) as (
                code_http,
                code_base,
                code_ws_base,
                _,
            ), _serve_http_app(cpa_proxy_app, closer=close_subport_proxy_app) as (cpa_http, cpa_base, _, _):
                # 1. embed_only rejects Sec-Fetch-Dest: document (403), allows same-site iframe GET navigate.
                doc_blocked = await cpa_http.fetch(
                    cpa_base + "/hello",
                    headers={
                        "Sec-Fetch-Site": "same-site",
                        "Sec-Fetch-Mode": "navigate",
                        "Sec-Fetch-Dest": "document",
                        "Cookie": auth_cookie,
                    },
                    raise_error=False,
                )
                assert doc_blocked.code == 403

                iframe_ok = await cpa_http.fetch(
                    cpa_base + "/hello?foo=1",
                    headers={
                        "Sec-Fetch-Site": "same-site",
                        "Sec-Fetch-Mode": "navigate",
                        "Sec-Fetch-Dest": "iframe",
                        "Cookie": auth_cookie,
                    },
                    raise_error=False,
                )
                assert iframe_ok.code == 200
                assert "X-Frame-Options" not in iframe_ok.headers
                assert iframe_ok.headers["Content-Security-Policy"] == f"frame-ancestors 'self' {_ORIGIN}"

                # 2. HTTP forwarding injects secret header, strips ws_code_inst and workspace_user, and keeps upstream cookies.
                fwd = await code_http.fetch(
                    code_base + "/inspect?ws_code_inst=instaaaa&keep=yes",
                    headers={**_FETCH, "Cookie": f"{auth_cookie}; upstream_pref=1"},
                    raise_error=False,
                )
                assert fwd.code == 200
                payload = json.loads(fwd.body)
                assert payload["query"] == "keep=yes"
                assert payload["auth"] == "Bearer injected-upstream-token"
                assert received_http_headers[-1].get("Cookie") == "upstream_pref=1"

                # 3. SSE streams first chunk BEFORE upstream finishes (zero buffering!).
                parser = SseParser()
                sse_q: asyncio.Queue[SseEvent] = asyncio.Queue()

                def _on_chunk(chunk: bytes) -> None:
                    for ev in parser.feed(chunk):
                        sse_q.put_nowait(ev)

                sse_fut = code_http.fetch(
                    HTTPRequest(
                        code_base + "/sse",
                        headers={**_FETCH, "Cookie": auth_cookie},
                        streaming_callback=_on_chunk,
                        request_timeout=10.0,
                    ),
                    raise_error=False,
                )
                first_ev = await asyncio.wait_for(sse_q.get(), _TIMEOUT)
                assert first_ev.event == "tick" and first_ev.data == "first"
                sse_release.set()
                second_ev = await asyncio.wait_for(sse_q.get(), _TIMEOUT)
                assert second_ev.event == "tick" and second_ev.data == "second"
                sse_resp = await asyncio.wait_for(sse_fut, _TIMEOUT)
                assert sse_resp.code == 200

                # 4. /__ws/code/{claim,state,owner,evicted,released} + /api/code/owner on main app.
                claim_a = await code_http.fetch(
                    code_base + "/__ws/code/claim",
                    method="POST",
                    body=json.dumps({"inst": "instaaaa"}).encode(),
                    headers={**_FETCH, "Content-Type": "application/json", "Cookie": auth_cookie},
                    raise_error=False,
                )
                assert claim_a.code == 200
                assert json.loads(claim_a.body)["owner"] == "instaaaa"

                main_owner = await main_http.fetch(
                    main_base + "/api/code/owner?inst=instaaaa&now=1",
                    headers={**_FETCH, "Cookie": auth_cookie},
                    raise_error=False,
                )
                assert main_owner.code == 200
                assert json.loads(main_owner.body)["owner"] is True

                evicted_page = await code_http.fetch(
                    code_base + "/__ws/code/evicted",
                    headers={**_FETCH, "Cookie": auth_cookie},
                    raise_error=False,
                )
                assert evicted_page.code == 200 and "代码已在另一处打开".encode() in evicted_page.body

                # 5. WS proxy strips ws_code_inst, relays traffic, rejects stale inst with 4409, evicts old owner on takeover!
                ws_stale = await websocket_connect(HTTPRequest(
                    code_ws_base + "/ws/chan?ws_code_inst=instzzzz",
                    headers={**_FETCH, "Origin": _ORIGIN, "Cookie": auth_cookie},
                    connect_timeout=_TIMEOUT,
                    request_timeout=_TIMEOUT,
                ))
                try:
                    assert await asyncio.wait_for(ws_stale.read_message(), _TIMEOUT) is None
                    assert ws_stale.close_code == 4409
                finally:
                    ws_stale.close()

                ws_a = await websocket_connect(HTTPRequest(
                    code_ws_base + "/ws/chan?ws_code_inst=instaaaa&v=1",
                    headers={**_FETCH, "Origin": _ORIGIN, "Cookie": auth_cookie},
                    connect_timeout=_TIMEOUT,
                    request_timeout=_TIMEOUT,
                ))
                try:
                    await ws_a.write_message("ping")
                    assert await asyncio.wait_for(ws_a.read_message(), _TIMEOUT) == "echo:ping"
                    assert received_ws_queries[-1] == "v=1"

                    # Long-poll /__ws/code/owner wakes up + ws_a closes with 4409 when instbbbb claims!
                    poll_fut = code_http.fetch(
                        code_base + "/__ws/code/owner?inst=instaaaa&wait=1&timeout=5",
                        headers={**_FETCH, "Cookie": auth_cookie},
                        raise_error=False,
                    )
                    await asyncio.sleep(0.05)
                    claim_b = await code_http.fetch(
                        code_base + "/__ws/code/claim",
                        method="POST",
                        body=json.dumps({"inst": "instbbbb"}).encode(),
                        headers={**_FETCH, "Content-Type": "application/json", "Cookie": auth_cookie},
                        raise_error=False,
                    )
                    assert claim_b.code == 200
                    poll_resp = await asyncio.wait_for(poll_fut, _TIMEOUT)
                    poll_data = json.loads(poll_resp.body)
                    assert poll_data["changed"] is True and poll_data["owner"] is False and poll_data["owner_id"] == "instbbbb" and poll_data["is_owner"] is False

                    assert await asyncio.wait_for(ws_a.read_message(), _TIMEOUT) is None
                    assert ws_a.close_code == 4409
                finally:
                    ws_a.close()

                # Handover state save from evicted instaaaa succeeds once, then rejected.
                st_ok = await code_http.fetch(
                    code_base + "/__ws/code/state",
                    method="POST",
                    body=json.dumps({"inst": "instaaaa", "state": {"db": "vscode-web-state-db-2", "k": 1}}).encode(),
                    headers={**_FETCH, "Content-Type": "application/json", "Cookie": auth_cookie},
                    raise_error=False,
                )
                assert st_ok.code == 200 and json.loads(st_ok.body)["ok"] is True
                st_late = await code_http.fetch(
                    code_base + "/__ws/code/state",
                    method="POST",
                    body=json.dumps({"inst": "instaaaa", "state": {"db": "vscode-web-state-db-2", "k": 2}}).encode(),
                    headers={**_FETCH, "Content-Type": "application/json", "Cookie": auth_cookie},
                    raise_error=False,
                )
                assert st_late.code == 200 and json.loads(st_late.body) == {"ok": False}

                rel_b = await code_http.fetch(
                    code_base + "/__ws/code/released",
                    method="POST",
                    body=json.dumps({"inst": "instbbbb"}).encode(),
                    headers={**_FETCH, "Content-Type": "application/json", "Cookie": auth_cookie},
                    raise_error=False,
                )
                assert rel_b.code == 200 and json.loads(rel_b.body)["ok"] is True

    asyncio.run(run())


def test_control_panel_bundle_disabled_zero_and_cli_registration(tmp_path: Path) -> None:
    """Verify disabled-means-zero and CLI registration; card behavior is covered by test_wave8_control_panel*.py."""
    config = _make_config(tmp_path, require_password=False)

    # 1. Disabled-means-zero: without control-panel bundle, every route returns 404.
    async def _check_disabled() -> None:
        app = create_workspace_app(config)
        async with _serve_http_app(app, closer=close_workspace_app) as (http, base, _, _):
            for path in (
                "/api/admin/policy/compaction",
                "/api/ucp/routes",
                "/api/ucp/compaction",
                "/api/cpa/overrides",
                "/api/searxng-rag/policy",
                "/api/colab/status",
                "/api/hosts",
                "/api/vpnbox/status",
                "/api/claude/settings",
                "/api/claude/mcp",
                "/api/svc/restart",
            ):
                resp = await http.fetch(base + path, headers=_FETCH, raise_error=False)
                assert resp.code == 404, (path, resp.code)

    asyncio.run(_check_disabled())

    # 2. Verify CLI loader registers control-panel and subport flags cleanly.
    loaded = load_optional_bundles(["control-panel"], config)
    assert [b.name for b in loaded] == ["control-panel"]
    for b in loaded:
        b.close()

    parsed_cli = build_arg_parser().parse_args([
        "--docs-root", str(config.docs_root),
        "--state-dir", str(config.state_dir),
        "--cache-dir", str(config.cache_dir),
        "--enable", "control-panel",
        "--enable-proxies",
        "--subport-upstream", "code=http://127.0.0.1:29100",
    ])
    assert parsed_cli.enable_proxies is True
    assert parse_subport_upstreams(parsed_cli.subport_upstream) == {"code": "http://127.0.0.1:29100"}


def test_run_server_with_enable_proxies_starts_and_shuts_down_cleanly(tmp_path: Path) -> None:
    """Exercise run_server(enable_proxies=True) startup and clean teardown on ephemeral loopback ports."""
    config = _make_config(tmp_path)

    async def _run() -> None:
        stop = asyncio.Event()
        ready: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(
            run_server(
                config,
                host="127.0.0.1",
                port=0,
                enable_bundles=("control-panel",),
                use_pty=False,
                enable_proxies=True,
                subport_upstreams={"code": "http://127.0.0.1:19100"},
                stop_event=stop,
                on_listening=lambda _label, _h, p: (not ready.done()) and ready.set_result(p),
            )
        )
        http = AsyncHTTPClient(force_instance=True)
        try:
            port = await asyncio.wait_for(ready, _TIMEOUT)
            caps = await http.fetch(f"http://127.0.0.1:{port}/api/capabilities", headers=_FETCH, raise_error=False)
            assert caps.code == 200
            assert "control-panel" in json.loads(caps.body)["bundles"]
            stop.set()
            assert await asyncio.wait_for(task, _TIMEOUT) == port
        finally:
            http.close()
            if not task.done():
                stop.set()
                await asyncio.wait_for(task, _TIMEOUT)

    asyncio.run(_run())


def test_validate_bundle_routes_ws_exact_match_and_sys_prefix_reservation() -> None:
    """validate_bundle_routes allows /ws/voice and /ws/explain while blocking /ws, /ws/sys, and /ws/sys/x."""

    class _OptWsHandler(BaseHandler):
        def get(self) -> None:
            self.write({})

    claimed: set[str] = set()
    accepted = validate_bundle_routes(
        "ws-opt",
        [(r"/ws/voice", _OptWsHandler), (r"/ws/explain", _OptWsHandler)],
        base_handler=BaseHandler,
        claimed_patterns=claimed,
    )
    assert [pattern for pattern, _ in accepted] == ["/ws/voice", "/ws/explain"]

    for forbidden in ("/ws", "/ws/sys", "/ws/sys/x"):
        with pytest.raises(ValueError, match="may not shadow core route"):
            validate_bundle_routes(
                "ws-bad",
                [(forbidden, _OptWsHandler)],
                base_handler=BaseHandler,
                claimed_patterns=set(),
            )



# ---------------------------------------------------------------------------
# Hardening regressions (adversarial review findings 1-16).
# ---------------------------------------------------------------------------

_PLAIN_BODY = b"PLAIN-BODY-0123456789-" * 64


async def _ws_connect_status(url: str, headers: dict[str, str]) -> int | None:
    """Return the HTTP status of a refused WebSocket upgrade, or None if it was accepted."""
    try:
        sock = await websocket_connect(HTTPRequest(url, headers=headers, connect_timeout=_TIMEOUT, request_timeout=_TIMEOUT))
    except Exception as exc:  # tornado raises HTTPClientError for non-101 responses
        return getattr(exc, "code", -1)
    sock.close()
    return None


def test_subport_auth_ws_origin_embed_gzip_and_hop_by_hop_hardening(tmp_path: Path) -> None:
    """Findings 1/2/4/5/10: no loopback bypass, socket-derived WS origins, embed gate, identity encoding, Connection tokens."""
    config = _make_config(tmp_path, require_password=True)
    cookie = f"workspace_user={SessionAuth(config).issue_cookie_value()}"
    seen: list[dict[str, str]] = []

    class _Upstream(web.RequestHandler):
        def get(self, subpath: str) -> None:
            seen.append(dict(self.request.headers))
            wants_gzip = "gzip" in (self.request.headers.get("Accept-Encoding") or "")
            if subpath == "forcegzip" or (subpath == "plain" and wants_gzip):
                self.set_header("Content-Encoding", "gzip")
                self.write(gzip.compress(_PLAIN_BODY))
                return
            self.write(_PLAIN_BODY)

        def post(self, subpath: str) -> None:
            self.write(b"posted")

    class _UpstreamWs(websocket.WebSocketHandler):
        def check_origin(self, origin: str) -> bool:
            return True

        async def on_message(self, message: str | bytes) -> None:
            await self.write_message(f"echo:{message}")

    async def run() -> None:
        upstream = web.Application([(r"/ws/(.*)", _UpstreamWs), (r"/(.*)", _Upstream)])
        async with _serve_http_app(upstream) as (_, up_base, _, _):
            plain_spec = SubPortProxySpec(name="bifrost", port_offset=1, upstream_url=up_base, serve_offset=4)
            embed_spec = SubPortProxySpec(name="cpa", port_offset=2, upstream_url=up_base, embed_only=True, serve_offset=5)
            plain_app = create_subport_proxy_app(config, plain_spec, main_origin=_ORIGIN, auth=SessionAuth(config))
            embed_app = create_subport_proxy_app(config, embed_spec, main_origin=_ORIGIN, auth=SessionAuth(config))
            async with _serve_http_app(plain_app, closer=close_subport_proxy_app) as (
                http, base, ws_base, port,
            ), _serve_http_app(embed_app, closer=close_subport_proxy_app) as (ehttp, ebase, _, _):
                # 1. Unauthenticated loopback HTTP GET/POST and WS upgrades are refused (no loopback bypass).
                unauth_get = await http.fetch(base + "/plain", headers=_FETCH, raise_error=False)
                assert unauth_get.code == 401
                unauth_post = await http.fetch(
                    base + "/plain", method="POST", body=b"{}", headers={**_FETCH, "Content-Type": "application/json"},
                    raise_error=False,
                )
                assert unauth_post.code == 401
                unauth_ws = await websocket_connect(HTTPRequest(
                    ws_base + "/ws/echo", headers={**_FETCH, "Origin": _ORIGIN},
                    connect_timeout=_TIMEOUT, request_timeout=_TIMEOUT,
                ))
                try:
                    assert await asyncio.wait_for(unauth_ws.read_message(), _TIMEOUT) is None
                    assert unauth_ws.close_code == 4401
                finally:
                    unauth_ws.close()

                # 2. DNS rebinding: attacker Host + matching Origin is refused; listener-derived origins work.
                evil_host = f"evil.example.invalid:{port}"
                assert await _ws_connect_status(
                    ws_base + "/ws/echo",
                    {**_FETCH, "Origin": f"http://{evil_host}", "Host": evil_host, "Cookie": cookie},
                ) == 403
                for own_origin in (f"http://127.0.0.1:{port}", f"http://localhost:{port}"):
                    sock = await websocket_connect(HTTPRequest(
                        ws_base + "/ws/echo",
                        headers={**_FETCH, "Origin": own_origin, "Cookie": cookie},
                        connect_timeout=_TIMEOUT,
                        request_timeout=_TIMEOUT,
                    ))
                    try:
                        await sock.write_message("hi")
                        assert await asyncio.wait_for(sock.read_message(), _TIMEOUT) == "echo:hi"
                    finally:
                        sock.close()

                # 4 + 10. Identity encoding pinned, Connection-nominated headers and workspace_user stripped, upstream cookies kept.
                ok = await http.fetch(
                    base + "/plain",
                    headers={**_FETCH, "Cookie": f"{cookie}; upstream_pref=1", "Connection": "X-Evil-Hop", "X-Evil-Hop": "s3cr3t", "X-Keep": "ok"},
                    raise_error=False,
                )
                assert ok.code == 200 and ok.body == _PLAIN_BODY
                fwd = seen[-1]
                assert fwd.get("Accept-Encoding") == "identity"
                assert "X-Evil-Hop" not in fwd and fwd.get("X-Keep") == "ok"
                assert fwd.get("Cookie") == "upstream_pref=1"
                # An upstream ignoring identity keeps its Content-Encoding paired with the raw bytes.
                forced = await http.fetch(base + "/forcegzip", headers={**_FETCH, "Cookie": cookie}, raise_error=False)
                assert forced.code == 200 and forced.body == _PLAIN_BODY

                # 5. embed_only: authenticated non-browser (no Fetch Metadata) passes per legacy _embed_only_ok;
                # browser top-level, cross-site, and same-site non-frame requests are refused.
                async def embed(headers: dict[str, str]) -> int:
                    resp = await ehttp.fetch(ebase + "/plain", headers={**headers, "Cookie": cookie}, raise_error=False)
                    return resp.code

                assert await embed({}) == 200  # authenticated non-browser request (no Sec-Fetch-*)
                assert await embed({"Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"}) == 403
                assert await embed({"Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}) == 403
                assert await embed({"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}) == 403
                assert await embed({"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}) == 403
                assert await embed({"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"}) == 403
                assert await embed({"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"}) == 200
                assert await embed({"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}) == 200
                assert await embed({"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "script"}) == 200

    asyncio.run(run())


def test_forwarded_headers_connection_tokens_and_case_insensitive_injection(tmp_path: Path) -> None:
    """Finding 10: dynamic Connection tokens stripped; injected header never coexists with a case variant."""
    secret_file = tmp_path / "inject.token"
    secret_file.write_text("injected-token", encoding="utf-8")
    os.chmod(secret_file, 0o600)
    ref = SecretRef(name="inj", source="plain_file", location=str(secret_file), require_mode_0600=True)
    broker = CredentialBroker()
    assert _connection_tokens([("Connection", "keep-alive, X-A"), ("connection", " x-b ,")]) == {"keep-alive", "x-a", "x-b"}

    for inject_name, client_name in (("Authorization", "authorization"), ("authorization", "Authorization")):
        spec = SubPortProxySpec(
            name="code", port_offset=6, upstream_url="http://127.0.0.1:1", header_inject_secret_ref=ref,
            header_inject_name=inject_name,
        )
        out = _build_forwarded_headers(
            {
                client_name: "Bearer client-spoof",
                "Connection": "keep-alive, X-Evil-Hop",
                "X-Evil-Hop": "1",
                "Accept-Encoding": "gzip, br",
                "Cookie": "workspace_user=x",
                "X-Keep": "ok",
            },
            spec,
            broker,
        )
        auth_keys = [k for k in out if k.lower() == "authorization"]
        assert auth_keys == [inject_name]
        assert out[inject_name] == "Bearer injected-token"
        assert not any(k.lower() in {"x-evil-hop", "connection", "cookie"} for k in out)
        assert out["Accept-Encoding"] == "identity" and out["X-Keep"] == "ok"

    # A configured but unresolvable secret still strips the client-supplied spoof.
    missing = SubPortProxySpec(
        name="code", port_offset=6, upstream_url="http://127.0.0.1:1",
        header_inject_secret_ref=SecretRef(name="gone", source="plain_file", location=str(tmp_path / "absent")),
    )
    assert "Authorization" not in _build_forwarded_headers({"Authorization": "Bearer spoof"}, missing, broker)


def test_code_ws_requires_inst_release_drops_sockets_and_lease_file_is_nofollow(tmp_path: Path) -> None:
    """Findings 6/14: WS without ws_code_inst closes 4409, mark_released drops sockets, symlink/FIFO lease ignored."""

    class _FakeSock:
        def __init__(self) -> None:
            self.closed: list[int] = []

        def close(self, code: int, reason: str) -> None:
            self.closed.append(code)

    svc = CodeOwnerService(tmp_path / "unit-owner.json")
    svc.claim("instunit1")
    fake = _FakeSock()
    svc.register_socket("instunit1", fake)  # type: ignore[arg-type]
    svc.mark_released("instunit1")
    assert fake.closed == [] and svc.owner() == "instunit1"

    # Symlinked lease file pointing at a valid owner document is refused, never read through.
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"owner": "instevil1", "generation": 1, "state": None}), encoding="utf-8")
    link = tmp_path / "linked-owner.json"
    link.symlink_to(target)
    assert CodeOwnerService(link).owner() is None
    fifo = tmp_path / "fifo-owner.json"
    os.mkfifo(fifo)
    assert CodeOwnerService(fifo).owner() is None
    regular = tmp_path / "regular-owner.json"
    regular.write_text(json.dumps({"owner": "instgood1", "generation": 1, "state": None}), encoding="utf-8")
    assert CodeOwnerService(regular).owner() == "instgood1"

    config = _make_config(tmp_path, require_password=True)
    cookie = f"workspace_user={SessionAuth(config).issue_cookie_value()}"

    class _UpstreamWs(websocket.WebSocketHandler):
        def check_origin(self, origin: str) -> bool:
            return True

        async def on_message(self, message: str | bytes) -> None:
            await self.write_message(f"echo:{message}")

    async def run() -> None:
        upstream = web.Application([(r"/(.*)", _UpstreamWs)])
        owner = CodeOwnerService(config.state_dir / "code-owner.json")
        async with _serve_http_app(upstream) as (_, up_base, _, _):
            spec = SubPortProxySpec(name="code", port_offset=6, upstream_url=up_base, serve_offset=9)
            app = create_subport_proxy_app(config, spec, code_owner=owner, main_origin=_ORIGIN, auth=SessionAuth(config))
            async with _serve_http_app(app, closer=close_subport_proxy_app) as (http, base, ws_base, _):
                headers = {**_FETCH, "Origin": _ORIGIN, "Cookie": cookie}
                claim = await http.fetch(
                    base + "/__ws/code/claim", method="POST", body=json.dumps({"inst": "instcccc"}).encode(),
                    headers={**_FETCH, "Content-Type": "application/json", "Cookie": cookie}, raise_error=False,
                )
                assert claim.code == 200

                # Untagged WS is admitted (legacy rule), then evicted when a new owner claims.
                bare = await websocket_connect(HTTPRequest(ws_base + "/ws/chan", headers=headers))
                try:
                    await bare.write_message("ping")
                    assert await asyncio.wait_for(bare.read_message(), _TIMEOUT) == "echo:ping"

                    live = await websocket_connect(HTTPRequest(ws_base + "/ws/chan?ws_code_inst=instcccc", headers=headers))
                    try:
                        await live.write_message("ping")
                        assert await asyncio.wait_for(live.read_message(), _TIMEOUT) == "echo:ping"
                        released = await http.fetch(
                            base + "/__ws/code/released", method="POST", body=json.dumps({"inst": "instcccc"}).encode(),
                            headers={**_FETCH, "Content-Type": "application/json", "Cookie": cookie}, raise_error=False,
                        )
                        assert released.code == 200
                        # After released, reconnects from instcccc are still admitted until another claims.
                        again = await websocket_connect(HTTPRequest(ws_base + "/ws/chan?ws_code_inst=instcccc", headers=headers))
                        try:
                            await again.write_message("after-release")
                            assert await asyncio.wait_for(again.read_message(), _TIMEOUT) == "echo:after-release"
                            take = await http.fetch(
                                base + "/__ws/code/claim", method="POST", body=json.dumps({"inst": "instdddd"}).encode(),
                                headers={**_FETCH, "Content-Type": "application/json", "Cookie": cookie}, raise_error=False,
                            )
                            assert take.code == 200
                            assert await asyncio.wait_for(bare.read_message(), _TIMEOUT) is None and bare.close_code == 4409
                            assert await asyncio.wait_for(live.read_message(), _TIMEOUT) is None and live.close_code == 4409
                            assert await asyncio.wait_for(again.read_message(), _TIMEOUT) is None and again.close_code == 4409
                        finally:
                            again.close()
                    finally:
                        live.close()
                finally:
                    bare.close()

    asyncio.run(run())


def test_bundle_route_regex_bypasses_and_selection_bridge_ack_timeout(tmp_path: Path, monkeypatch) -> None:
    """Findings 12/15: compiled-regex reservation probes and ack_timeout_s honored + tmux-mode bridge wiring."""

    class _Opt(BaseHandler):
        def get(self) -> None:
            self.write({})

    accepted = validate_bundle_routes(
        "ok",
        [(r"/ws/voice", _Opt), (r"/ws/explain", _Opt), (r"/(?:ws/voice)", _Opt), (r"/(?:ws/explain)", _Opt),
         (r"/api/kb/asset/(.+)", _Opt), (r"/api/raw/([^/]+)/(.*)", _Opt)],
        base_handler=BaseHandler,
        claimed_patterns=set(),
    )
    assert len(accepted) == 6
    for bypass in ("/ws", "/ws.*", "/ws/?", "/ws(?:)", "/ws/sys.*", "/api/tmux/.*", "/(.*)", "/[w]s",
                   "/(?:login)", "/login$", "/stat[i]c/.+", "/api/file.*", "/api/(?:term)/file"):
        with pytest.raises(ValueError, match="may not shadow core route"):
            validate_bundle_routes("bad", [(bypass, _Opt)], base_handler=BaseHandler, claimed_patterns=set())
    with pytest.raises(ValueError, match="Invalid optional route regex"):
        validate_bundle_routes("bad", [(r"/api/(", _Opt)], base_handler=BaseHandler, claimed_patterns=set())

    import mpworkspace.selection as selection_mod

    timeouts: list[float] = []

    def _fake_run_argv(argv, *, timeout: float, **_kw):
        timeouts.append(timeout)
        return _proc_ok(argv)

    monkeypatch.setattr(selection_mod, "run_argv", _fake_run_argv)
    bridge = NativeSelectionBridge(socket_name="iso-ack", ack_timeout_s=0.75)
    timeouts.clear()
    assert bridge.find_client(4242) is False
    assert bridge.ack_release(lambda _s: None) is True
    assert timeouts == [0.75]
    for bad_timeout in (0, -1.0, math.nan, math.inf):
        with pytest.raises(ValueError):
            NativeSelectionBridge(socket_name="iso-ack", ack_timeout_s=bad_timeout)

    config = _make_config(tmp_path)
    assert build_arg_parser().parse_args([
        "--docs-root", "d", "--state-dir", "s", "--cache-dir", "c", "--use-tmux",
    ]).use_tmux is True
    assert _build_terminal_service(config, use_pty=False, use_tmux=True) is None
    with pytest.raises(ValueError):
        _build_terminal_service(config, use_pty=True, use_tmux=True)  # no claude-select resolved
    plain = _build_terminal_service(config, use_pty=True)
    tmux_config = config.model_copy(update={"claude_select": sys.executable})
    tmux_svc = _build_terminal_service(tmux_config, use_pty=True, use_tmux=True, server_url="http://127.0.0.1:1")
    try:
        assert plain is not None and plain.sys_selection_bridge is None
        assert tmux_svc is not None and isinstance(tmux_svc.sys_selection_bridge, NativeSelectionBridge)
        assert tmux_svc.sys_selection_bridge._socket_name == config.tmux_socket
        assert tmux_svc.argv_for("main") == (sys.executable,)
        assert tmux_svc.argv_for("sys") == (sys.executable, "--shell")
        assert tmux_svc.session_for("sys") is None  # nothing spawned until a socket attaches
    finally:
        if plain is not None:
            plain.close()
        if tmux_svc is not None:
            tmux_svc.close()
