"""Reading-sync wire parity over real loopback HTTP: unnamed SSE frames, preview open/stat, op_id replay.

The SSE consumer below behaves like a browser ``EventSource`` whose page only installs
``onmessage``: frames with a non-empty ``event:`` field never reach it.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
from pathlib import Path
import re

import pytest
from tornado.httpclient import AsyncHTTPClient, HTTPRequest
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpcore.tmux import TmuxClient, TmuxTarget
from mpcore.watch import SseEvent, SseFramer, SseParser
from mpworkspace import reading_handlers
from mpworkspace.app import create_workspace_app
from mpworkspace.config import WorkspaceConfig
from mpworkspace.reading import ReadingService
from mpworkspace.terminal import TerminalService

_ORIGIN = "https://workspace.example.invalid"
_SAME = {"Sec-Fetch-Site": "same-origin"}
_TIMEOUT = 5
_LEGACY_ITEM_KEYS = {"id", "rel", "name", "abs", "ord", "rev", "opened_at", "updated_at"}
_FRAME = re.compile(rb"id: (\d+)\ndata: ([^\n]*)\n\n")
_TOO_MANY_OPEN = "最多同时保留 64 个已打开文件，请先关闭一些"


def _no_tmux(argv):
    pytest.fail(f"Unexpected tmux call in reading wire test: {argv!r}")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _tab_id(key: str) -> str:
    return _sha(key.encode())[:16]


class _OnMessage:
    """Deliver what ``EventSource.onmessage`` would see: events whose type is ``message``."""

    def __init__(self) -> None:
        self.parser = SseParser()
        self.raw = bytearray()
        self.messages: asyncio.Queue = asyncio.Queue()

    def feed(self, chunk: bytes) -> None:
        self.raw.extend(chunk)
        for event in self.parser.feed(chunk):
            if (event.event or "message") == "message":
                self.messages.put_nowait((event.id, json.loads(event.data)))

    async def next(self) -> tuple[str, dict]:
        return await asyncio.wait_for(self.messages.get(), _TIMEOUT)


class _Server:
    def __init__(self, http, base, app, docs):
        self.http, self.base, self.app, self.docs = http, base, app, docs
        self.streams = []

    @property
    def reading(self) -> ReadingService:
        return self.app.settings["workspace_reading"]

    async def call(self, path, data=None, *, headers=_SAME, body=None):
        if data is not None:
            body = json.dumps(data, ensure_ascii=False).encode()
        response = await self.http.fetch(
            self.base + path, method="GET" if body is None else "POST", body=body, raise_error=False,
            headers={"Content-Type": "application/json", **headers}, request_timeout=_TIMEOUT,
        )
        return response.code, json.loads(response.body)

    async def watch(self, path="/api/read/watch", headers=None) -> _OnMessage:
        consumer = _OnMessage()
        ready = asyncio.Event()

        def header_line(line: str) -> None:
            if line in ("\r\n", "\n"):
                ready.set()

        self.streams.append(self.http.fetch(HTTPRequest(
            self.base + path, headers={**_SAME, **(headers or {})}, streaming_callback=consumer.feed,
            header_callback=header_line, request_timeout=60,
        ), raise_error=False))
        # Headers are flushed only after the subscription is registered.
        await asyncio.wait_for(ready.wait(), _TIMEOUT)
        return consumer


@asynccontextmanager
async def _serve(tmp_path: Path):
    docs = tmp_path / "docs"
    docs.mkdir()
    config = WorkspaceConfig(
        docs_root=docs, state_dir=tmp_path / "state", cache_dir=tmp_path / "cache",
        allowed_origins={_ORIGIN}, tmux_socket="workspace-test-" + tmp_path.name,
    )
    terminal = TerminalService(config, tmux_client=TmuxClient(TmuxTarget(socket=config.tmux_socket), runner=_no_tmux))
    app = create_workspace_app(config, terminal_service=terminal)
    sockets = bind_sockets(0, address="127.0.0.1")
    server = HTTPServer(app)
    server.add_sockets(sockets)
    http = AsyncHTTPClient(force_instance=True)
    harness = _Server(http, f"http://127.0.0.1:{sockets[0].getsockname()[1]}", app, docs)
    try:
        yield harness
    finally:
        try:
            server.stop()
            await asyncio.wait_for(server.close_all_connections(), _TIMEOUT)
            if harness.streams:
                await asyncio.gather(*harness.streams, return_exceptions=True)
        finally:
            http.close()
            app.settings["workspace_pool"].shutdown()
            app.settings["workspace_files"].close()
            app.settings["workspace_reading"].close()


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_watch_frames_are_unnamed_legacy_payloads(tmp_path):
    async def run():
        async with _serve(tmp_path) as server:
            data = b"%PDF watched document"
            _write(server.docs / "papers" / "a.pdf", data)
            live = await server.watch()
            code, opened = await server.call("/api/preview/open", {
                "action": "open", "rel": "papers/a.pdf", "name": "Ünïcode 文档", "abs": False, "op_id": "op-1",
            })
            assert code == 200
            item_id = _tab_id("papers/a.pdf")
            event_id, event = await live.next()
            assert event_id == "1"
            assert event == {
                "kind": "open_list", "rev": opened["rev"], "action": "open", "id": item_id,
                "items": [{key: opened["item"][key] for key in _LEGACY_ITEM_KEYS}], "seq": 1,
            }
            assert set(event["items"][0]) == _LEGACY_ITEM_KEYS

            code, peek = await server.call("/api/read", {"open": {"rel": "papers/a.pdf"}})
            code, saved = await server.call("/api/read", {"save": {
                "rel": "papers/a.pdf", "pos": {"page": 4}, "base": peek["t"], "doc": peek["doc"], "ver": peek["ver"],
            }})
            assert code == 200 and "stale" not in saved
            assert await live.next() == ("2", {
                "kind": "pos", "rel": "papers/a.pdf", "t": saved["t"], "doc": _sha(data)[:20], "pos": {"page": 4},
                "seq": 2,
            })

            # A rename is an open with a new name, broadcast as action "open" as the legacy server did.
            rename = {"action": "open", "rel": "papers/a.pdf", "name": "B"}
            code, renamed = await server.call("/api/preview/open", rename)
            assert code == 200
            event_id, event = await live.next()
            assert (event_id, event["action"], event["items"][0]["name"], event["seq"]) == ("3", "open", "B", 3)
            code, closed = await server.call("/api/preview/open", {"action": "close", "id": item_id})
            assert code == 200 and closed["closed_id"] == item_id
            assert await live.next() == ("4", {
                "kind": "open_list", "rev": closed["rev"], "action": "close", "id": item_id, "items": [], "seq": 4,
            })

            raw = bytes(live.raw)
            frames = _FRAME.findall(raw)
            assert [int(seq) for seq, _ in frames] == [1, 2, 3, 4]
            assert b"".join(b"id: %s\ndata: %s\n\n" % frame for frame in frames) == raw
            assert b"event:" not in raw
            assert "Ünïcode 文档".encode() in raw  # Non-ASCII travels as UTF-8, not \\u escapes.

    asyncio.run(run())


def test_watch_resume_resync_and_overflow(tmp_path):
    async def run():
        async with _serve(tmp_path) as server:
            for name in ("a.txt", "b.txt", "c.txt"):
                _write(server.docs / name, name.encode())
            live = await server.watch()
            for name in ("a.txt", "b.txt", "c.txt"):
                assert (await server.call("/api/preview/open", {"action": "open", "rel": name}))[0] == 200
            history = [await live.next() for _ in range(3)]
            assert [event_id for event_id, _ in history] == ["1", "2", "3"]

            by_header = await server.watch(headers={"Last-Event-ID": "1"})
            assert [await by_header.next() for _ in range(2)] == history[1:]
            by_query = await server.watch("/api/read/watch?after=2")
            assert await by_query.next() == history[2]
            future = await server.watch(headers={"Last-Event-ID": "99"})
            assert await future.next() == ("3", {"kind": "resync", "seq": 3})

            # A subscriber whose queue overflows gets one resync carrying the overflowing seq, then live events.
            slow = await server.watch()
            base = 3
            for index in range(200):
                server.reading.watch.publish("pos", {"kind": "pos", "rel": "x", "t": index, "doc": None, "pos": None})
            first_id, first = await slow.next()
            overflow = base + 129
            assert (first_id, first) == (str(overflow), {"kind": "resync", "seq": overflow})
            assert (await slow.next())[1] == {"kind": "pos", "rel": "x", "t": 129, "doc": None, "pos": None,
                                              "seq": overflow + 1}

    asyncio.run(run())


def test_watch_rejects_empty_or_malformed_cursor_with_400(tmp_path):
    async def run():
        async with _serve(tmp_path) as server:
            _write(server.docs / "a.txt", b"a")
            assert (await server.call("/api/preview/open", {"action": "open", "rel": "a.txt"}))[0] == 200
            for path, headers in (
                ("/api/read/watch?after=0", {"Last-Event-ID": ""}),
                ("/api/read/watch?after=0", {"Last-Event-ID": "   "}),
                ("/api/read/watch?after=0", {"Last-Event-ID": "not-a-number"}),
                ("/api/read/watch?after=not-a-number", {}),
                ("/api/read/watch?after=", {}),
            ):
                response = await server.http.fetch(
                    server.base + path, headers={**_SAME, **headers}, raise_error=False, request_timeout=_TIMEOUT,
                )
                assert response.code == 400 and response.body == b"400\n"
                assert not response.headers.get("Content-Type", "").startswith("text/event-stream")
            # Control: a valid numeric Last-Event-ID or after replays the retained event.
            by_header = await server.watch(headers={"Last-Event-ID": "0"})
            assert (await by_header.next())[0] == "1"
            by_query = await server.watch("/api/read/watch?after=0")
            assert (await by_query.next())[0] == "1"

    asyncio.run(run())


def test_watch_keepalive_is_a_comment_not_a_message(tmp_path, monkeypatch):
    monkeypatch.setattr(reading_handlers._WatchHandler, "_keepalive_seconds", 0.05)

    async def run():
        async with _serve(tmp_path) as server:
            live = await server.watch()
            for _ in range(100):
                if b": ping\n\n" in live.raw:
                    break
                await asyncio.sleep(0.02)
            assert bytes(live.raw).startswith(b": ping\n\n")
            assert live.messages.empty()

    asyncio.run(run())


def test_named_frames_never_reach_onmessage():
    consumer = _OnMessage()
    # The shape BaseHandler._stream_watch emits: a named event.
    consumer.feed(SseFramer.encode(SseEvent(id="1", event="open_list", data='{"kind": "open_list"}')))
    assert consumer.messages.empty()
    consumer.feed(SseFramer.encode(SseEvent(id="2", data='{"kind": "resync", "seq": 2}')))
    assert consumer.messages.get_nowait() == ("2", {"kind": "resync", "seq": 2})


def test_named_frame_mutation_is_caught_over_http(tmp_path, monkeypatch):
    original = reading_handlers._legacy_frame

    def named(event):
        frame = original(event)
        return frame.replace(b"\ndata: ", f"\nevent: {event.event}\ndata: ".encode(), 1)

    monkeypatch.setattr(reading_handlers, "_legacy_frame", named)

    async def run():
        async with _serve(tmp_path) as server:
            _write(server.docs / "a.txt", b"a")
            live = await server.watch()
            assert (await server.call("/api/preview/open", {"action": "open", "rel": "a.txt"}))[0] == 200
            for _ in range(100):
                if b"\n\n" in live.raw:
                    break
                await asyncio.sleep(0.02)
            assert b"event: open_list\n" in live.raw
            assert live.messages.empty()

    asyncio.run(run())


def test_preview_open_legacy_statuses_and_bodies(tmp_path):
    async def run():
        async with _serve(tmp_path) as server:
            _write(server.docs / "a.txt", b"a")
            bad = {"ok": False, "error": "bad_request"}
            assert await server.call("/api/preview/open", {"action": "open", "rel": "missing.txt"}) == (
                400, {**bad, "detail": "rel"})
            assert await server.call("/api/preview/open", {"action": "rename", "rel": "a.txt"}) == (
                400, {**bad, "detail": "action"})
            assert await server.call("/api/preview/open", []) == (400, bad)
            assert await server.call("/api/preview/open", body=b"{not json") == (400, bad)
            assert await server.call("/api/preview/open", {"action": "close", "id": "0123456789abcdef"}) == (
                400, {"ok": False, "error": "not_found"})
            assert await server.call("/api/preview/open", {"action": "close"}) == (400, {**bad, "detail": "id|rel"})
            assert await server.call("/api/preview/open", {"action": "open", "rel": "a.txt", "doc_key": 3}) == (
                400, {**bad, "detail": "doc_key"})
            # Unknown keys are ignored, as the legacy server ignored them.
            code, opened = await server.call("/api/preview/open", {"action": "open", "rel": "a.txt", "extra": 1})
            assert code == 200 and opened["ok"] is True and opened["item"]["name"] == "a.txt"
            item = opened["item"]
            for if_rev in (True, None, "1"):
                close = {"action": "close", "id": item["id"], "if_rev": if_rev}
                assert await server.call("/api/preview/open", close) == (400, {**bad, "detail": "if_rev"})
            code, stale = await server.call("/api/preview/open", {"action": "close", "id": item["id"], "if_rev": 99})
            assert code == 200 and stale["ok"] is False and stale["stale"] is True
            assert stale["rev"] == opened["rev"] and stale["items"] == opened["items"]
            code, same = await server.call("/api/preview/open", {"action": "open", "rel": "a.txt"})
            assert code == 200 and same["rev"] == opened["rev"] and same["item"] == item
            # Closing by path resolves the same id; closing an already closed tab changes nothing.
            code, closed = await server.call("/api/preview/open", {"action": "close", "rel": "./a.txt"})
            assert code == 200 and closed["closed_id"] == item["id"] and closed["items"] == []
            code, again = await server.call("/api/preview/open", {"action": "close", "id": item["id"]})
            assert code == 200 and again["rev"] == closed["rev"]

            for index in range(64):
                _write(server.docs / f"f{index:02}.txt", b"x")
                assert (await server.call("/api/preview/open", {"action": "open", "rel": f"f{index:02}.txt"}))[0] == 200
            assert await server.call("/api/preview/open", {"action": "open", "rel": "a.txt"}) == (
                400, {"ok": False, "error": "too_many_open", "detail": _TOO_MANY_OPEN})
            code, listed = await server.call("/api/preview/open")
            assert code == 200 and len(listed["items"]) == 64 and listed["ok"] is True
            assert [entry["ord"] for entry in listed["items"]] == sorted(entry["ord"] for entry in listed["items"])

    asyncio.run(run())


def test_preview_open_abs_follows_same_page_policy_and_stat_probes_it(tmp_path):
    async def run():
        async with _serve(tmp_path) as server:
            outside = _write(tmp_path / "outside" / "paper.pdf", b"outside the root")
            local = _write(server.docs / "local.txt", b"local")
            key = f"abs:{outside.resolve()}"
            code, empty = await server.call("/api/preview/stat")
            assert code == 200 and empty == {"ok": True, "at": empty["at"], "states": {}} and type(empty["at"]) is int
            code, opened = await server.call("/api/preview/open", {
                "action": "open", "rel": str(outside), "name": "Paper", "abs": True, "op_id": "abs-1",
            })
            assert code == 200
            assert {key: opened["item"][key] for key in ("id", "rel", "name", "abs")} == {
                "id": _tab_id(key), "rel": key, "name": "Paper", "abs": True,
            }
            # A request without Fetch Metadata (non-browser, same machine) is also same-page.
            code, plain = await server.call("/api/preview/open", {"action": "open", "rel": "local.txt"}, headers={})
            assert code == 200 and len(plain["items"]) == 2

            st, lst = outside.stat(), local.stat()

            def state(info):
                return {"status": "ok", "ver": f"{info.st_mtime_ns}-{info.st_size}",
                        "meta": f"{info.st_dev}-{info.st_ino}-{info.st_mtime_ns}-{info.st_ctime_ns}-{info.st_size}"}

            code, probe = await server.call("/api/preview/stat")
            assert code == 200 and probe["ok"] is True and type(probe["at"]) is int
            assert probe["states"] == {_tab_id(key): state(st), _tab_id("local.txt"): state(lst)}
            code, posted = await server.call("/api/preview/stat", {"items": [
                {"id": "flag", "rel": str(outside), "abs": True}, {"id": "prefix", "rel": key},
                {"id": "gone", "rel": "gone.txt"},
            ]})
            assert code == 200 and posted["states"] == {
                "flag": state(st), "prefix": state(st), "gone": {"status": "missing", "ver": None, "meta": None},
            }
            refused = (400, {"ok": False, "error": "bad_request", "detail": "items"})
            for items in ([], [{"id": str(i), "rel": "local.txt"} for i in range(65)], [{"rel": "x"}],
                          [{"id": "x", "rel": 5}], [{"id": "", "rel": "x"}], ["x"], None):
                assert await server.call("/api/preview/stat", {"items": items}) == refused
            assert await server.call("/api/preview/stat", [{"id": "x", "rel": "local.txt"}]) == refused
            assert await server.call("/api/preview/stat?items=%7Bbad") == refused

            # Defence in depth behind the ingress gate: a foreign page never resolves absolute paths.
            status, body = await server.reading.change_open_list(
                {"action": "open", "rel": str(outside), "abs": True}, allow_abs=False,
            )
            assert (status, body) == (400, {"ok": False, "error": "bad_request", "detail": "rel"})
            response = await server.http.fetch(
                server.base + "/api/preview/open", method="POST", raise_error=False, request_timeout=_TIMEOUT,
                body=json.dumps({"action": "open", "rel": str(outside), "abs": True}),
                headers={"Content-Type": "application/json", "Sec-Fetch-Site": "cross-site"},
            )
            assert response.code == 403 and str(outside).encode() not in response.body

    asyncio.run(run())


def test_op_id_replays_every_outcome_like_legacy(tmp_path):
    async def run():
        async with _serve(tmp_path) as server:
            for name in ("a.txt", "b.txt"):
                _write(server.docs / name, name.encode())
            first = await server.call("/api/preview/open", {"action": "open", "rel": "a.txt", "op_id": "o1"})
            replay = await server.call("/api/preview/open", {"action": "open", "rel": "b.txt", "op_id": "o1"})
            assert replay == first
            assert [item["rel"] for item in (await server.call("/api/preview/open"))[1]["items"]] == ["a.txt"]

            # Refusals are remembered too: the same op_id keeps answering not_found after the tab exists.
            missing = {"action": "close", "rel": "b.txt", "op_id": "c1"}
            assert await server.call("/api/preview/open", missing) == (400, {"ok": False, "error": "not_found"})
            assert (await server.call("/api/preview/open", {"action": "open", "rel": "b.txt"}))[0] == 200
            assert await server.call("/api/preview/open", missing) == (400, {"ok": False, "error": "not_found"})
            code, fresh = await server.call("/api/preview/open", {**missing, "op_id": "c2"})
            assert code == 200 and fresh["closed_id"] == _tab_id("b.txt")
            # Only nonempty string op_ids deduplicate; others are ignored rather than refused.
            for op_id in (5, "", None):
                for action in ("open", "close"):
                    body = {"action": action, "rel": "b.txt", "op_id": op_id}
                    assert (await server.call("/api/preview/open", body))[0] == 200

    asyncio.run(run())


def test_op_id_memory_is_lru_bounded_and_survives_restart(tmp_path):
    async def run():
        docs = tmp_path / "docs"
        for name in ("a.txt", "b.txt"):
            _write(docs / name, name.encode())
        config = WorkspaceConfig(docs_root=docs, state_dir=tmp_path / "state", cache_dir=tmp_path / "cache")
        service = ReadingService(config)
        try:
            async def call(payload):
                return await service.change_open_list(payload, allow_abs=True)

            assert (await call({"action": "open", "rel": "a.txt", "op_id": "keep"}))[0] == 200
            assert (await call({"action": "open", "rel": "b.txt", "op_id": "drop"}))[0] == 200
            await call({"action": "close", "rel": "a.txt", "op_id": "close-a"})
            await call({"action": "close", "rel": "b.txt", "op_id": "close-b"})
            kept = await call({"action": "open", "rel": "a.txt", "op_id": "keep"})  # Touch: newest again.
            for index in range(253):
                assert (await call({"action": "close", "id": f"{index:016x}", "op_id": f"fill-{index}"}))[0] == 400
            # 257 remembered operations: the least recently used one ("drop") was forgotten, "keep" was not.
            assert await call({"action": "open", "rel": "a.txt", "op_id": "keep"}) == kept
            assert (await service.list_open())["items"] == []
            status, reopened = await call({"action": "open", "rel": "b.txt", "op_id": "drop"})
            assert status == 200 and [item["rel"] for item in reopened["items"]] == ["b.txt"]
        finally:
            service.close()
        restarted = ReadingService(config)
        try:
            assert await restarted.change_open_list({"action": "open", "rel": "a.txt", "op_id": "keep"}) == kept
        finally:
            restarted.close()

    asyncio.run(run())


def test_close_forgets_pointer_and_reads_drive_last_active(tmp_path):
    async def run():
        async with _serve(tmp_path) as server:
            for name in ("a.txt", "b.txt"):
                _write(server.docs / name, name.encode() * 4)
            await server.call("/api/read", {"open": {"rel": "a.txt", "name": "A"}})
            for name in ("a.txt", "b.txt"):
                await server.call("/api/preview/open", {"action": "open", "rel": name})
            listed = (await server.call("/api/preview/open"))[1]
            assert listed["last_active_id"] == _tab_id("b.txt")
            # A position saved through the multiplexed protocol makes its tab the most recently active.
            code, saved = await server.call("/api/read", {"save": {"rel": "a.txt", "pos": {"page": 2}}})
            assert code == 200 and saved["ok"] is True
            listed = (await server.call("/api/preview/open"))[1]
            assert listed["last_active_id"] == _tab_id("a.txt") and listed["active_rev"] == saved["t"]

            await server.call("/api/preview/open", {"action": "close", "id": _tab_id("b.txt")})
            assert (await server.call("/api/read", {"last": True}))[1]["rel"] == "a.txt"
            await server.call("/api/preview/open", {"action": "close", "id": _tab_id("a.txt")})
            assert await server.call("/api/read", {"last": True}) == (200, {"rel": None})

            # Malformed /api/read bodies answer the legacy JSON refusal.
            assert await server.call("/api/read", body=b"[1]") == (400, {"error": "bad_request"})
            assert await server.call("/api/read", {"unknown": True}) == (
                400, {"error": "bad_request", "detail": "need open|save|close|last"})

    asyncio.run(run())
