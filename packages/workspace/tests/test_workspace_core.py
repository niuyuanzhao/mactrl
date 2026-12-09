"""Exercise the Workspace contracts over real loopback HTTP, SSE, and WebSocket."""

from __future__ import annotations

import asyncio
import builtins
from collections import Counter
from contextlib import asynccontextmanager
import hashlib
from html.parser import HTMLParser
from http.cookies import SimpleCookie
import io
import json
import os
from pathlib import Path
import sqlite3
import threading
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from tornado.httpclient import AsyncHTTPClient, HTTPClientError, HTTPRequest
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
from tornado.websocket import websocket_connect

from mpcore import fs
from mpcore.sqlite import SqliteStore
from mpcore.tmux import TmuxClient, TmuxTarget
from mpcore.watch import SseParser
from mpworkspace import files as workspace_files
from mpworkspace.app import BaseHandler, close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig, hash_password
from mpworkspace.term_links import resolve_file_uri, resolve_path_link, split_docs_root
from mpworkspace.terminal import TerminalService

_ORIGIN = "https://workspace.example.invalid"
_FETCH = {"Sec-Fetch-Site": "same-origin"}
_TIMEOUT = 5
_PASSWORD = "test-only passphrase"
_STAT = "/api/preview/stat"
_OPEN = "/api/preview/open"
_READ = "/api/read"
_WATCH = "/api/read/watch"


def _no_tmux(argv):
    pytest.fail(f"Unexpected tmux call in Workspace test: {argv!r}")


class _RecordingTerminal(TerminalService):
    def __init__(self, config):
        tmux = TmuxClient(TmuxTarget(socket=config.tmux_socket), runner=_no_tmux)
        super().__init__(config, tmux_client=tmux)
        self.attached = []

    def attach(self, channel, client_id, generation):
        self.attached.append((channel, client_id, generation))


class _Client:
    def __init__(self, client, base):
        self.http = client
        self.base = base
        self.sockets = []
        self.streams = []

    async def request(self, path, *, data=None, body=None, headers=None, include_fetch=True):
        base_headers = _FETCH if include_fetch else {}
        headers = {**base_headers, **(headers or {})}
        if data is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data).encode()
        return await self.http.fetch(
            self.base + path,
            method="POST" if body is not None else "GET",
            body=body,
            headers=headers,
            follow_redirects=False,
            request_timeout=_TIMEOUT,
            raise_error=False,
        )

    async def json(self, path, *, data=None, status=200, headers=None, include_fetch=True):
        response = await self.request(path, data=data, headers=headers, include_fetch=include_fetch)
        assert response.code == status, response.body
        assert response.headers["Cache-Control"] == "no-store"
        if response.code >= 400 and response.headers["Content-Type"].startswith("text/plain"):
            return _legacy_error(response.code, response.body)
        assert response.headers["Content-Type"].startswith("application/json")
        return json.loads(response.body)

    async def connect(self, path, *, origin=_ORIGIN):
        headers = dict(_FETCH)
        if origin is not None:
            headers["Origin"] = origin
        socket = await websocket_connect(HTTPRequest(
            self.base.replace("http:", "ws:", 1) + path,
            headers=headers,
            connect_timeout=_TIMEOUT,
            request_timeout=_TIMEOUT,
        ))
        self.sockets.append(socket)
        return socket


@asynccontextmanager
async def _serve(tmp_path, *, password_required=False, with_documents=False):
    docs = tmp_path / "docs"
    docs.mkdir()
    credentials = {}
    if password_required:
        salt, digest = hash_password(_PASSWORD)
        credentials = {"require_password": True, "password_salt": salt, "password_hash": digest}
    config = WorkspaceConfig(
        docs_root=docs,
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        allowed_origins={_ORIGIN},
        tmux_socket="workspace-test-" + tmp_path.name,
        **credentials,
    )
    terminal = _RecordingTerminal(config)
    bundles = ()
    if with_documents:
        from mpdocuments.bundle import DocumentsBundle

        bundles = (DocumentsBundle.from_workspace_config(config),)
    initial_tasks = asyncio.all_tasks()
    app = create_workspace_app(config, terminal_service=terminal, bundles=bundles)
    setup_tasks = asyncio.all_tasks() - initial_tasks
    sockets = bind_sockets(0, address="127.0.0.1")
    server = HTTPServer(app)
    server.add_sockets(sockets)
    http = AsyncHTTPClient(force_instance=True)
    client = _Client(http, f"http://127.0.0.1:{sockets[0].getsockname()[1]}")
    try:
        yield client, config, app, terminal, setup_tasks
    finally:
        try:
            for socket in client.sockets:
                socket.close()
            server.stop()
            await asyncio.wait_for(server.close_all_connections(), _TIMEOUT)
            if client.streams:
                await asyncio.gather(*client.streams, return_exceptions=True)
        finally:
            http.close()
            close_workspace_app(app)


def _legacy_error(code, body):
    """Check a legacy error body ("<code>\\n", or the 401 challenge text) and describe it."""
    expected = b"Authentication required\n" if code == 401 else f"{code}\n".encode()
    assert body == expected, body
    return {"error": {"status": code}}


def _query(path, **arguments):
    return path + "?" + urlencode(arguments)


def _meta(path):
    st = path.stat()
    return f"{st.st_dev}-{st.st_ino}-{st.st_mtime_ns}-{st.st_ctime_ns}-{st.st_size}"


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
def test_fetch_metadata_rejects_before_auth_or_body(tmp_path, monkeypatch, site):
    async def run():
        async with _serve(tmp_path, password_required=True) as (client, _, app, _, _):
            assert (await client.request("/api/version")).code == 401
            assert (await client.request("/")).code == 302
            denied_headers = {"Sec-Fetch-Site": site}
            auth = app.settings["workspace_auth"]
            auth_calls = []
            body_chunks = []

            def verify_cookie(value):
                auth_calls.append(value)
                return False

            real_receive = BaseHandler.data_received

            def receive(handler, chunk):
                body_chunks.append(chunk)
                return real_receive(handler, chunk)

            with monkeypatch.context() as patch:
                patch.setattr(auth, "verify_cookie_value", verify_cookie)
                patch.setattr(BaseHandler, "data_received", receive)
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection("127.0.0.1", urlsplit(client.base).port), _TIMEOUT,
                )
                try:
                    # Withhold the promised body so passing proves rejection happened at header stage.
                    writer.write((
                        f"POST {_OPEN} HTTP/1.1\r\n"
                        f"Host: {urlsplit(client.base).netloc}\r\n"
                        f"Sec-Fetch-Site: {site}\r\n"
                        "Content-Type: application/json\r\n"
                        "Content-Length: 4096\r\n"
                        "Connection: close\r\n\r\n"
                    ).encode())
                    await writer.drain()
                    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), _TIMEOUT)
                    raw_body = await asyncio.wait_for(reader.read(), _TIMEOUT)
                finally:
                    writer.close()
                    await writer.wait_closed()
                assert head.startswith(b"HTTP/1.1 403 ")
                assert raw_body == b"403\n"
                api = await client.json(_OPEN, data={"action": "open"}, headers=denied_headers, status=403)
                assert api["error"]["status"] == 403
                login = await client.request("/login", body=b"not-a-form", headers=denied_headers)
                assert login.code == 403  # Same-origin would instead parse or reject the form type.
                api_nav = await client.request(_query(_OPEN, x="1"), headers={
                    **denied_headers, "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document",
                })
                assert api_nav.code == 403
            assert auth_calls == []
            assert body_chunks == []
            # Legacy parity: a top-level cross-site navigation to "/" is admitted (then sent to /login).
            landing = await client.request("/", headers={
                **denied_headers, "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document",
            })
            assert landing.code == 302

    asyncio.run(run())


class _LoginMarkup(HTMLParser):
    def __init__(self, body):
        super().__init__(convert_charrefs=True)
        self.forms = []
        self.inputs = {}
        self.buttons = []
        self.feed(body.decode())
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.forms.append(attrs)
        elif tag == "input":
            self.inputs[attrs.get("name")] = attrs
        elif tag == "button":
            self.buttons.append(attrs)


def test_login_form_redirects_and_signed_session(tmp_path):
    async def run():
        async with _serve(tmp_path, password_required=True) as (client, _, _, _, _):
            target = '/?q="<preview>"&page=2'
            navigation = await client.request(_query("/", q='"<preview>"', page=2), headers={
                "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document",
            })
            assert navigation.code == 302
            assert navigation.headers["Cache-Control"] == "no-store"
            location = urlsplit(navigation.headers["Location"])
            assert (location.netloc, location.path) == ("", "/login")
            assert parse_qs(location.query)["next"] == [navigation.request.url.removeprefix(client.base)]
            assert (await client.json("/api/version", status=401))["error"]["status"] == 401

            form_response = await client.request(_query("/login", next=target))
            assert form_response.code == 200
            assert form_response.headers["Cache-Control"] == "no-store"
            assert form_response.headers["Content-Type"].startswith("text/html")
            markup = _LoginMarkup(form_response.body)
            assert [(form["method"].lower(), form["action"]) for form in markup.forms] == [("post", "/login")]
            assert any(button.get("type") == "submit" for button in markup.buttons)
            username, password = (markup.inputs[name] for name in ("username", "password"))
            assert username["autocomplete"] == "username"
            assert (password["type"], password["autocomplete"]) == ("password", "current-password")
            assert username["id"] and password["id"] and username["id"] != password["id"]
            assert markup.inputs["next"]["type"] == "hidden"
            assert markup.inputs["next"]["value"] == target
            assert target.encode() not in form_response.body
            repeat = _LoginMarkup((await client.request("/login")).body)
            assert [repeat.inputs[name]["id"] for name in ("username", "password")] == [username["id"], password["id"]]

            async def login(password, next_url):
                return await client.request(
                    "/login", body=urlencode({"username": "workspace", "password": password, "next": next_url}).encode(),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )

            rejected = await login("wrong test password", "/")
            assert rejected.code == 401
            assert "Set-Cookie" not in rejected.headers
            safe_next = "/?page=2"
            success = await login(_PASSWORD, safe_next)
            assert success.code == 302
            assert success.headers["Location"] == safe_next
            assert success.headers["Cache-Control"] == "no-store"
            session = SimpleCookie(success.headers["Set-Cookie"])["workspace_user"]
            assert session["httponly"]
            assert session["samesite"].lower() == "lax"
            cookie = {"Cookie": f"workspace_user={session.value}"}
            assert (await client.json("/api/version", headers=cookie, include_fetch=False))["version"]
            await client.json("/api/version", headers={"Cookie": f"workspace_user={session.value}tampered"}, status=401)
            logout = await client.request("/logout", body=b"", headers=cookie)
            assert (logout.code, logout.headers["Location"]) == (302, "/login")
            assert SimpleCookie(logout.headers["Set-Cookie"])["workspace_user"].value == ""

            for unsafe in ("https://other.example.invalid/", "//other.example.invalid/", "/%2Fother.example.invalid/"):
                page = await client.request(_query("/login", next=unsafe))
                assert _LoginMarkup(page.body).inputs["next"]["value"] == "/"
            assert (await login(_PASSWORD, "/%2Fother.example.invalid/")).headers["Location"] == "/"

    asyncio.run(run())


def test_stat_get_and_post_are_passive_and_share_observations(tmp_path, monkeypatch):
    async def run():
        async with _serve(tmp_path) as (client, config, _, _, _):
            local = config.docs_root / "local.txt"
            cloud = config.docs_root / "cloud.txt"
            local.write_text("locally available", encoding="utf-8")
            cloud.write_text("placeholder fixture", encoding="utf-8")
            assert (await client.request(_query("/api/file", rel=local.name, stat=1))).code == 200
            expected = {}
            for path, status in ((local, "ok"), (cloud, "dataless")):
                st = path.stat()
                expected[path.stem] = {"status": status, "ver": f"{st.st_mtime_ns}-{st.st_size}", "meta": _meta(path)}
            expected["missing"] = {"status": "missing", "ver": None, "meta": None}
            expected["outside"] = {"status": "unknown", "ver": None, "meta": None}
            outside = tmp_path / "outside.txt"
            outside.write_text("must not be probed", encoding="utf-8")
            (config.docs_root / "escape").symlink_to(outside)
            items = [
                {"id": "local", "rel": local.name}, {"id": "cloud", "rel": cloud.name, "abs": False},
                {"id": "missing", "rel": "not-there.txt"}, {"id": "outside", "rel": "escape"},
            ]
            real_stat = fs.stat_passive
            probes = []
            prohibited = []

            def passive(path):
                path = Path(path)
                probes.append(path.name)
                result = real_stat(path)
                if path.name == cloud.name:
                    return result.model_copy(update={"status": "dataless", "flags": fs.SF_DATALESS})
                return result

            def forbid(*args, **kwargs):
                prohibited.append("content or SQLite access")
                raise AssertionError(prohibited[-1])

            with monkeypatch.context() as patch:
                patch.setattr(fs, "stat_passive", passive)
                for owner in (builtins, io, os):
                    patch.setattr(owner, "open", forbid)
                for operation in ("read", "transaction", "_apply_migrations"):
                    patch.setattr(SqliteStore, operation, forbid)
                get, post = await asyncio.gather(
                    client.json(_query(_STAT, items=json.dumps(items))),
                    client.json(_STAT, data={"items": items}),
                )
            assert prohibited == []
            assert Counter(probes) == {local.name: 1, cloud.name: 1, "not-there.txt": 1}
            for batch in (get, post):
                assert type(batch["at"]) is int and batch["at"] > 0
                assert batch["states"] == expected
            for invalid in ([], [{"id": str(i), "rel": local.name} for i in range(65)]):
                await client.json(_STAT, data={"items": invalid}, status=400)
            # Legacy parity: same-page abs probes resolve; cross-site requests stay blocked.
            abs_probe = await client.json(_STAT, data={"items": [{"id": "host", "rel": str(outside), "abs": True}]})
            assert abs_probe["states"]["host"]["status"] == "ok"
            denied_abs = await client.request(_STAT, data={"items": [{"id": "host", "rel": str(outside), "abs": True}]},
                                              headers={"Sec-Fetch-Site": "cross-site"}, include_fetch=False)
            assert denied_abs.code == 403

    asyncio.run(run())


def test_directory_listing_defaults_to_mtime(tmp_path):
    async def run():
        async with _serve(tmp_path) as (client, config, app, _, _):
            for name, mtime in (("a.txt", 1_700_000_000), ("z.txt", 1_700_000_001)):
                path = config.docs_root / name
                path.touch()
                os.utime(path, (mtime, mtime))
            (config.docs_root / "folder").mkdir()
            expected = ["folder", "z.txt", "a.txt"]
            for route, key in (("/api/files", "items"), ("/api/list", "entries")):
                default = await client.json(route)
                named = await client.json(_query(route, sort="name"))
                assert [item["name"] for item in default[key]] == expected
                assert [item["name"] for item in named[key]] == ["folder", "a.txt", "z.txt"]
            assert [item["name"] for item in app.settings["workspace_files"].list_dir()] == expected

    asyncio.run(run())


@pytest.mark.parametrize("read_route", ["file", "view", "open", "peek"])
def test_fresh_read_bypasses_stat_cache_for_one_ttl(tmp_path, monkeypatch, read_route):
    now = 100.0
    monkeypatch.setattr(workspace_files, "monotonic", lambda: now)

    async def run():
        nonlocal now
        async with _serve(tmp_path, with_documents=read_route == "view") as (client, config, _, _, _):
            filename = {"view": "page.html", "open": "abs:page.txt"}.get(read_route, "page.txt")
            target = config.docs_root / filename
            sibling = config.docs_root / "unopened.txt"
            alias = config.docs_root / ("alias" + target.suffix)
            alias.symlink_to(target)
            for path in (target, sibling):
                path.write_text("initial")
            items = [{"id": path.stem, "rel": f"./{path.name}"} for path in (target, alias, sibling)]

            async def probe():
                return (await client.json(_STAT, data={"items": items}))["states"]

            seeded = await probe()
            target.write_text("edited before the fresh read")
            sibling.write_text("unopened edit")
            assert await probe() == seeded

            if read_route == "file":
                response = await client.request(_query("/api/file", rel=alias.name))
                assert response.code == 200 and response.body == b"edited before the fresh read"
                read_meta = response.headers["X-Doc-Meta"]
            elif read_route == "view":
                read_meta = (await client.json("/api/view", data={"path": alias.name}))["meta"]
            else:
                absolute = read_route == "peek"
                request = {"rel": str(alias) if absolute else alias.name, "abs": absolute}
                read_meta = (await client.json(_READ, data={read_route: request}))["meta"]
            assert read_meta == _meta(target)
            after_read = await probe()
            assert after_read[target.stem]["meta"] == read_meta
            assert after_read[alias.stem] == after_read[target.stem]
            assert after_read[sibling.stem] == seeded[sibling.stem]

            now += config.stat_ttl_seconds / 2
            target.write_text("another edit inside the bypass window")
            inside_window = await probe()
            assert inside_window[target.stem]["meta"] == _meta(target)
            assert inside_window[sibling.stem] == seeded[sibling.stem]

            now += config.stat_ttl_seconds / 2
            after_window = await probe()
            assert after_window[sibling.stem]["meta"] == _meta(sibling)
            target.write_text("cache should work again after the TTL")
            assert await probe() == after_window

    asyncio.run(run())


def test_fresh_read_fences_old_stat_worker_past_bypass_window(tmp_path, monkeypatch):
    now = 100.0
    monkeypatch.setattr(workspace_files, "monotonic", lambda: now)

    async def run():
        nonlocal now
        async with _serve(tmp_path) as (client, config, _, _, _):
            target = config.docs_root / "page.txt"
            target.write_text("old")
            old_meta = _meta(target)
            started, release = asyncio.Event(), threading.Event()
            loop = asyncio.get_running_loop()
            real_probe = workspace_files._preview_state

            def delayed_probe(key):
                state = real_probe(key)
                if state["meta"] == old_meta:
                    loop.call_soon_threadsafe(started.set)
                    assert release.wait(_TIMEOUT), "old stat probe was not released"
                return state

            monkeypatch.setattr(workspace_files, "_preview_state", delayed_probe)
            request = {"items": [{"id": "page", "rel": target.name}]}
            old_request = asyncio.create_task(client.json(_STAT, data=request))
            try:
                await asyncio.wait_for(started.wait(), _TIMEOUT)
                target.write_text("new revision")
                read = await client.request(_query("/api/file", rel=target.name))
                assert read.code == 200 and read.body == b"new revision"
                fresh = await client.json(_STAT, data=request)
                assert fresh["states"]["page"]["meta"] == _meta(target)
                now += config.stat_ttl_seconds
            finally:
                release.set()
                old_response = await old_request
            assert old_response["states"]["page"]["meta"] == old_meta
            after_window = await client.json(_STAT, data=request)
            assert after_window["states"]["page"]["meta"] == _meta(target)

    asyncio.run(run())


def test_file_metadata_containment_and_exclusive_upload(tmp_path):
    async def run():
        async with _serve(tmp_path) as (client, config, _, _, _):
            docs = config.docs_root
            outside = tmp_path / "outside.txt"
            outside.write_bytes(b"outside fixture")
            (docs / "link.txt").symlink_to(outside)
            (docs / "outside-dir").symlink_to(tmp_path, target_is_directory=True)
            missing_before = await client.json(_STAT, data={"items": [{"id": "u", "rel": "a space.txt"}]})
            assert missing_before["states"]["u"]["status"] == "missing"
            upload = _query("/api/upload", rel="a space.txt")
            payload = b"workspace upload\n\x00\xff"
            first = await client.request(upload, body=payload)
            assert first.code == 200, first.body
            assert json.loads(first.body) == {
                "ok": True, "name": "a space.txt", "rel": "a space.txt", "bytes": len(payload), "renamed": False,
            }
            present_after = await client.json(_STAT, data={"items": [{"id": "u", "rel": "a space.txt"}]})
            assert present_after["states"]["u"]["status"] == "ok"
            second = await client.request(upload, body=b"must not overwrite")
            assert second.code == 200 and json.loads(second.body)["name"] == "a space (2).txt"
            assert (docs / "a space.txt").read_bytes() == payload
            assert [p.name for p in docs.iterdir() if p.name.endswith(".lock") or ".part-" in p.name] == []
            asset = await client.request(_query("/api/file", rel="a space.txt"))
            assert (asset.code, asset.body) == (200, payload)
            # Not valid UTF-8, so the legacy text branch falls through to a download.
            assert asset.headers["Content-Type"] == "application/octet-stream"
            assert asset.headers["Content-Disposition"].startswith('attachment; filename="a space.txt"')
            info = (docs / "a space.txt").stat()
            assert asset.headers["ETag"] == f'"{info.st_mtime_ns}-{info.st_size}"'
            assert asset.headers["Cache-Control"] == "private, no-cache"
            (docs / "plain.md").write_text("hello\n", encoding="utf-8")
            text = await client.request("/api/file?path=plain.md")
            assert text.headers["Content-Type"] == "text/plain; charset=utf-8"
            assert text.headers["X-Doc-Meta"] == _meta(docs / "plain.md")
            assert text.headers["Cache-Control"] == "no-store"
            for escape in ("../outside.txt", "link.txt", str(outside)):
                denied = await client.request(_query("/api/file", rel=escape))
                assert denied.code in (400, 403)
                assert "X-Doc-Meta" not in denied.headers
                assert outside.read_bytes() not in denied.body
            for escape in ("../escaped.txt", "outside-dir/escaped.txt", str(tmp_path / "escaped.txt")):
                denied = await client.request(_query("/api/upload", rel=escape), body=b"must not escape")
                assert denied.code in (400, 403)
            assert not (tmp_path / "escaped.txt").exists()

    asyncio.run(run())


def _tab(state, rel):
    return next(item for item in state["items"] if item["rel"] == rel)


def test_preview_open_revision_dedup_and_last_active(tmp_path):
    async def run():
        async with _serve(tmp_path) as (client, config, _, _, _):
            # Inspect the database before the first HTTP read can accidentally migrate it.
            db = config.state_dir / "reading.sqlite3"
            with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
                tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            conn.close()
            assert {"reading_progress", "preview_open", "preview_open_meta", "op_dedup"} <= tables
            for rel in ("first.txt", "second.txt"):
                (config.docs_root / rel).touch()
            operation = {"action": "open", "rel": "first.txt", "name": "First", "op_id": "open-first"}
            opened = await client.json(_OPEN, data=operation)
            assert opened["ok"] is True and len(opened["items"]) == 1
            first = _tab(opened, "first.txt")
            assert first["id"] == hashlib.sha256(b"first.txt").hexdigest()[:16]
            assert opened["last_active_id"] == first["id"]
            assert first["name"] == "First" and first["read_pos"] is None

            renamed = await client.json(_OPEN, data={"action": "open", "rel": "first.txt", "name": "New name"})
            current = _tab(renamed, "first.txt")
            assert current["id"] == first["id"] and current["name"] == "New name"
            assert current["rev"] > first["rev"] and renamed["rev"] > opened["rev"]
            assert current["updated_at"] > first["updated_at"]
            replayed = await client.json(_OPEN, data=operation)
            assert replayed["rev"] == opened["rev"]
            assert await client.json(_OPEN) == {key: renamed[key] for key in ("ok", "rev", "active_rev", "last_active_id", "items")}

            close = {"action": "close", "id": first["id"]}
            await client.json(_OPEN, data={**close, "if_rev": True}, status=400)
            stale = await client.json(_OPEN, data={**close, "if_rev": first["rev"]})
            assert stale["stale"] is True and stale["rev"] == renamed["rev"]
            assert _tab(stale, "first.txt") == current

            two = await client.json(_OPEN, data={"action": "open", "rel": "second.txt"})
            second = _tab(two, "second.txt")
            assert two["last_active_id"] == second["id"]
            pos = {"page": 3, "fraction": 0.25}
            read = await client.json(_READ, data={"doc_key": "first.txt", "pos": pos, "ver": "v1"})
            active = await client.json(_OPEN)
            assert active["last_active_id"] == first["id"] and active["rev"] == two["rev"] and active["active_rev"] > two["active_rev"]
            assert _tab(active, "first.txt")["read_pos"] == {key: read[key] for key in ("pos", "t", "ver")}

            closed = await client.json(_OPEN, data={**close, "if_rev": current["rev"], "op_id": "close-first"})
            assert closed["ok"] is True and closed["rev"] > active["rev"]
            assert closed["items"] == [second] and closed["last_active_id"] == second["id"]

    asyncio.run(run())


def test_preview_open_cap_is_atomic(tmp_path):
    async def run():
        async with _serve(tmp_path) as (client, config, _, _, _):
            names = [f"file-{i:02}.txt" for i in range(65)]
            for name in names:
                (config.docs_root / name).touch()
            for count, name in enumerate(names[:63], 1):
                state = await client.json(_OPEN, data={"action": "open", "rel": name})
                assert len(state["items"]) == count
            contenders = [{"action": "open", "rel": name} for name in names[63:]]
            replies = await asyncio.gather(*(client.request(_OPEN, data=entry) for entry in contenders))
            assert sorted(response.code for response in replies) == [200, 400]
            winner = json.loads(next(response.body for response in replies if response.code == 200))
            loser = json.loads(next(response.body for response in replies if response.code == 400))
            assert loser["error"] == "too_many_open"
            current = await client.json(_OPEN)
            assert current["rev"] == state["rev"] + 1 == winner["rev"]
            assert current["items"] == winner["items"] and len(current["items"]) == 64
            assert {item["rel"] for item in current["items"]} == set(names[:63]) | {winner["items"][-1]["rel"]}

    asyncio.run(run())


def test_read_progress_cas_returns_winning_state(tmp_path):
    async def run():
        async with _serve(tmp_path) as (client, _, _, _, _):
            doc_key = "sha256:document-content"
            path = _query(_READ, doc_key=doc_key)
            assert await client.json(path) is None
            start = {"doc_key": doc_key, "pos": {"page": 1}, "ver": "file-v1"}
            initial = await client.json(_READ, data=start)
            assert initial["ok"] is True and type(initial["t"]) is int
            winner = await client.json(_READ, data={**start, "base": initial["t"], "pos": {"page": 7}})
            assert winner["ok"] is True and winner["t"] > initial["t"]
            expected = {"t": winner["t"], "pos": {"page": 7}, "ver": "file-v1"}
            for base, version in (
                (initial["t"], "file-v1"),
                (winner["t"] + 5000, "file-v1"),
                (winner["t"], "old-file-version"),
            ):
                stale = await client.json(_READ, data={**start, "base": base, "ver": version})
                assert stale["stale"] is True
                assert {key: stale[key] for key in expected} == expected
            await client.json(_READ, data={**start, "base": True}, status=400)
            await client.json(_query(_READ, doc_key=""), status=400)
            stored = await client.json(path)
            assert {key: stored[key] for key in expected} == expected
            assert await client.json(_query(_READ, doc_key="sha256:other-content")) is None

    asyncio.run(run())


class _WatchStream:
    def __init__(self, client, path, *, headers=None):
        parser = SseParser()
        self.events = asyncio.Queue()

        def collect(chunk):
            for event in parser.feed(chunk):
                if event.event != "watch_sync":
                    self.events.put_nowait(event)

        self.reply = client.http.fetch(HTTPRequest(
            client.base + path,
            headers={**_FETCH, **(headers or {})},
            streaming_callback=collect,
            request_timeout=30,
        ), raise_error=False)
        client.streams.append(self.reply)

    async def next(self, kind):
        event = await asyncio.wait_for(self.events.get(), _TIMEOUT)
        assert event.event is None, "legacy EventSource.onmessage requires unnamed data frames"
        assert event.id is not None
        payload = json.loads(event.data)
        assert payload["kind"] == kind
        return int(event.id), payload


def test_watch_delivers_commits_replays_cursors_and_resyncs(tmp_path):
    async def run():
        async with _serve(tmp_path) as (client, config, _, _, _):
            rel = "watched.txt"
            (config.docs_root / rel).touch()
            opened = await client.json(_OPEN, data={"action": "open", "rel": rel})
            # The first replay establishes subscription readiness without depending on a greeting.
            live = _WatchStream(client, _query(_WATCH, after=0))
            open_seq, open_event = await live.next("open_list")
            assert open_event["rev"] == (await client.json(_OPEN))["rev"] == opened["rev"]
            assert _tab(open_event, rel)["id"] == opened["last_active_id"]

            doc_key = "sha256:watched-content"
            query = _query(_READ, doc_key=doc_key)
            pos = {"doc_key": doc_key, "pos": {"page": 4}, "ver": "v1"}
            write = asyncio.create_task(client.json(_READ, data=pos))
            try:
                read_seq, read_event = await live.next("read_pos")
                assert read_seq > open_seq
                expected = {"pos": pos["pos"], "t": read_event["t"], "ver": "v1"}
                assert read_event["doc_key"] == doc_key
                stored = await client.json(query)
                assert {key: stored[key] for key in expected} == expected
            finally:
                saved = await write
            assert saved["t"] == read_event["t"]
            stale = await client.json(_READ, data={**pos, "pos": {"page": 1}, "base": saved["t"] - 1})
            assert stale["stale"] is True
            renamed = await client.json(_OPEN, data={"action": "open", "rel": rel, "name": "Renamed", "doc_key": doc_key})
            rename_seq, rename_event = await live.next("open_list")
            assert rename_seq > read_seq and rename_event["action"] == "open"
            assert _tab(renamed, rel)["read_pos"] == expected
            closed = await client.json(_OPEN, data={"action": "close", "id": opened["last_active_id"]})
            close_seq, close_event = await live.next("open_list")
            assert close_seq > rename_seq
            assert close_event["items"] == closed["items"] == []

            by_header = _WatchStream(client, _WATCH, headers={"Last-Event-ID": str(open_seq)})
            assert await by_header.next("read_pos") == (read_seq, read_event)
            assert await by_header.next("open_list") == (rename_seq, rename_event)
            assert await by_header.next("open_list") == (close_seq, close_event)
            by_query = _WatchStream(client, _query(_WATCH, after=rename_seq))
            assert await by_query.next("open_list") == (close_seq, close_event)
            for after in (-1, close_seq + 100):
                resync = _WatchStream(client, _query(_WATCH, after=after))
                assert (await resync.next("resync"))[0] == close_seq

    asyncio.run(run())


async def _echo(socket, payload):
    text = json.dumps(payload) if isinstance(payload, dict) else payload
    await socket.write_message(text)
    reply = await asyncio.wait_for(socket.read_message(), _TIMEOUT)
    while reply == json.dumps(["setup", {}]):
        reply = await asyncio.wait_for(socket.read_message(), _TIMEOUT)
    assert json.loads(reply) == ["stdout", text]


async def _closed_with(socket, code):
    assert await asyncio.wait_for(socket.read_message(), _TIMEOUT) is None
    assert socket.close_code == code


def test_terminal_origin_passive_admission_and_takeover(tmp_path):
    async def run():
        async with _serve(tmp_path) as (client, _, app, terminal, _):
            # Legacy close semantics: the upgrade completes, then the socket closes with 4403.
            for origin in (None, "null", "https://other.example.invalid"):
                denied = await client.connect("/ws", origin=origin)
                await _closed_with(denied, 4403)
            assert terminal.attached == []

            main = await client.connect("/ws?passive=1")
            await _echo(main, "main owner")
            old = terminal.attached[0]
            assert old[0] == "main"
            passive = await client.connect("/ws?passive=1")
            await _closed_with(passive, 4409)
            assert terminal.attached == [old]
            await _echo(main, "still owns main")

            shell = await client.connect("/ws/sys?passive=1")
            await _echo(shell, "independent system shell")
            assert [attachment[0] for attachment in terminal.attached] == ["main", "sys"]
            old_handler = app.settings["workspace_sockets"][old[1]]
            takeover = await client.connect("/ws")
            await _closed_with(main, 4409)
            await _echo(takeover, {"input": "successor", "seq": 1})
            assert [attachment[0] for attachment in terminal.attached] == ["main", "sys", "main"]
            current = terminal.attached[-1]
            assert current[1] != old[1] and current[2] > old[2]
            assert not terminal.verify_owner(*old)
            assert terminal.verify_owner(*current)
            # A late frame reaching the displaced handler must be dropped before write_message.
            stale_writes = []
            old_handler.write_message = lambda *args, **kwargs: stale_writes.append((args, kwargs))
            await old_handler.on_message("stale frame")
            assert stale_writes == []
            await _echo(shell, "still owns system shell")

    asyncio.run(run())


def test_disabled_modules_have_no_routes_or_startup_tasks(tmp_path):
    async def run():
        async with _serve(tmp_path) as (client, config, _, _, setup_tasks):
            assert config.modules.model_dump() == dict.fromkeys(
                ("documents", "translation", "explainer", "knowledge", "voice", "admin"), False,
            )
            assert not setup_tasks
            assert (await client.json("/api/version"))["version"]
            disabled_paths = (
                "/api/documents", "/api/translate", "/api/explain", "/api/knowledge", "/api/voice", "/api/admin",
                "/api/tr/cache", "/api/explain/sessions", "/api/kb/notes", "/api/voice/status", "/api/svc/status",
            )
            for path in disabled_paths:
                assert (await client.json(path, status=404))["error"]["status"] == 404
                assert (await client.json(path, data={}, status=404))["error"]["status"] == 404

    asyncio.run(run())


def test_chunked_limit_attach_cleanup_selection_and_links(tmp_path):
    async def run():
        async with _serve(tmp_path, password_required=True) as (client, config, _, terminal, _):
            # Login accepts whitespace before Content-Type parameters and oversized chunked login returns JSON 413.
            ok_login = await client.request(
                "/login",
                body=urlencode({"username": "workspace", "password": _PASSWORD, "next": "/"}).encode(),
                headers={"Content-Type": "application/x-www-form-urlencoded ; charset=utf-8"},
            )
            assert ok_login.code == 302
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", urlsplit(client.base).port), _TIMEOUT,
            )
            try:
                oversize = b"a" * (20 * 1024)
                writer.write((
                    "POST /login HTTP/1.1\r\n"
                    f"Host: {urlsplit(client.base).netloc}\r\n"
                    "Sec-Fetch-Site: same-origin\r\n"
                    "Content-Type: application/x-www-form-urlencoded\r\n"
                    "Transfer-Encoding: chunked\r\n"
                    "Connection: close\r\n\r\n"
                    f"{len(oversize):x}\r\n"
                ).encode() + oversize + b"\r\n0\r\n\r\n")
                await writer.drain()
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), _TIMEOUT)
                body = await asyncio.wait_for(reader.read(), _TIMEOUT)
            finally:
                writer.close()
                await writer.wait_closed()
            assert head.startswith(b"HTTP/1.1 413 ")
            assert body == b"413\n"

            # Pane-scoped selection ownership never disturbs sibling panes or non-owner claims.
            assert terminal.claim_selection("%1", "client-a") == {"pane_id": "%1", "owner_client": "client-a"}
            assert terminal.claim_selection("%2", "client-b") == {"pane_id": "%2", "owner_client": "client-b"}
            assert not terminal.release_selection("%1", "client-b")
            assert terminal.selection_owner("%1") == "client-a"
            assert terminal.release_selection("%1", "client-a")
            assert terminal.selection_owner("%1") is None
            assert terminal.selection_owner("%2") == "client-b"

            # Terminal links (legacy shape): FILE://LOCALHOST, line fragments/suffixes, rel vs abs, refusals.
            inside = config.docs_root / "note.md"
            outside = tmp_path / "external.txt"
            inside.write_text("hi", encoding="utf-8")
            outside.write_text("ext", encoding="utf-8")
            docs = str(config.docs_root)
            assert split_docs_root(resolve_file_uri(f"FILE://LOCALHOST{inside.resolve()}#L3C2"), docs) == {
                "rel": "note.md", "name": "note.md", "line": 3, "column": 2}
            assert split_docs_root(resolve_path_link("note.md:7", [docs]), docs) == {
                "rel": "note.md", "name": "note.md", "line": 7}
            assert split_docs_root(resolve_file_uri(f"file://{outside.resolve()}"), docs)["abs"] == str(outside.resolve())
            for bad in ("file://host.example/x", f"file://{inside}?q=1", "file:relative"):
                with pytest.raises(ValueError):
                    resolve_file_uri(bad)
            with pytest.raises(ValueError):
                resolve_path_link("missing.md", [docs])
            with pytest.raises(ValueError):
                resolve_path_link("note.md", [])

            # Failing attach() must release the exclusive lease instead of leaking it permanently.
            cookie = SimpleCookie(ok_login.headers["Set-Cookie"])["workspace_user"].value
            real_attach = terminal.attach
            fail_once = {"boom": True}

            def flaky_attach(channel, client_id, generation):
                if fail_once["boom"]:
                    fail_once["boom"] = False
                    raise RuntimeError("simulated attach failure")
                return real_attach(channel, client_id, generation)

            terminal.attach = flaky_attach
            broken = await websocket_connect(HTTPRequest(
                client.base.replace("http:", "ws:", 1) + "/ws",
                headers={**_FETCH, "Origin": _ORIGIN, "Cookie": f"workspace_user={cookie}"},
                connect_timeout=_TIMEOUT,
                request_timeout=_TIMEOUT,
            ))
            client.sockets.append(broken)
            assert await asyncio.wait_for(broken.read_message(), _TIMEOUT) is None
            assert terminal.lease_snapshot("main").holder is None
            recovered = await websocket_connect(HTTPRequest(
                client.base.replace("http:", "ws:", 1) + "/ws?passive=1",
                headers={**_FETCH, "Origin": _ORIGIN, "Cookie": f"workspace_user={cookie}"},
                connect_timeout=_TIMEOUT,
                request_timeout=_TIMEOUT,
            ))
            client.sockets.append(recovered)
            await _echo(recovered, "recovered after attach error")

    asyncio.run(run())


def test_optional_bundle_mounting_validation_and_teardown(tmp_path):
    from mpworkspace.app import close_workspace_app, create_workspace_app
    from mpworkspace.bundles import BundleContext
    from mpworkspace.config import WorkspaceConfig, hash_password

    class _DemoBundle:
        name = "demo"

        def __init__(self):
            self.closed = 0

        def routes(self, ctx: BundleContext):
            class _DemoHandler(ctx.base_handler):
                def get(self):
                    self.write({"bundle": "demo", "ok": True})

            return [(r"/api/demo/ping", _DemoHandler)]

        def close(self):
            self.closed += 1

    class _BadCoreShadowBundle(_DemoBundle):
        name = "shadow"

        def routes(self, ctx: BundleContext):
            class _ShadowHandler(ctx.base_handler):
                def get(self):
                    self.write({})

            return [(r"/api/files/hijack", _ShadowHandler)]

    class _BadPublicBundle(_DemoBundle):
        name = "public_bypass"

        def routes(self, ctx: BundleContext):
            class _PublicHandler(ctx.base_handler):
                _public = True

                def get(self):
                    self.write({})

            return [(r"/api/demo/public", _PublicHandler)]

    class _BadRawHandlerBundle(_DemoBundle):
        name = "raw_handler"

        def routes(self, ctx: BundleContext):
            from tornado import web

            class _Raw(web.RequestHandler):
                def get(self):
                    self.write({})

            return [(r"/api/demo/raw", _Raw)]

    salt, digest = hash_password(_PASSWORD)
    config = WorkspaceConfig(
        docs_root=tmp_path / "docs",
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        allowed_origins=(_ORIGIN,),
        require_password=True,
        password_salt=salt,
        password_hash=digest,
        cookie_secret=b"k" * 32,
    )
    config.docs_root.mkdir()

    # Reject core route shadowing, _public=True auth bypass, non-BaseHandler, and duplicate bundle names.
    for bad in (_BadCoreShadowBundle(), _BadPublicBundle(), _BadRawHandlerBundle()):
        with pytest.raises((ValueError, TypeError)):
            create_workspace_app(config, bundles=[bad])
    with pytest.raises(ValueError):
        create_workspace_app(config, bundles=[_DemoBundle(), _DemoBundle()])

    # Valid opt-in bundle mounts cleanly behind IngressGuard + SessionAuth and closes on teardown.
    async def run():
        bundle = _DemoBundle()
        app = create_workspace_app(config, bundles=[bundle])
        server = HTTPServer(app)
        sockets = bind_sockets(0, "127.0.0.1")
        server.add_sockets(sockets)
        http = AsyncHTTPClient(force_instance=True)
        client = _Client(http, f"http://127.0.0.1:{sockets[0].getsockname()[1]}")
        try:
            # Unauthenticated fails with 401; cross-site fails with 403 before auth.
            assert (await client.json("/api/demo/ping", status=401))["error"]["status"] == 401
            assert (await client.json("/api/demo/ping", headers={"Sec-Fetch-Site": "cross-site"}, status=403))["error"]["status"] == 403
            login = await client.request(
                "/login",
                body=urlencode({"username": "workspace", "password": _PASSWORD, "next": "/"}).encode(),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            assert login.code == 302
            cookie = SimpleCookie(login.headers["Set-Cookie"])["workspace_user"].value
            reply = await client.json("/api/demo/ping", headers={"Cookie": f"workspace_user={cookie}"})
            assert reply == {"bundle": "demo", "ok": True}
        finally:
            http.close()
            server.stop()
            await server.close_all_connections()
            close_workspace_app(app)
        assert bundle.closed == 1

    asyncio.run(run())
