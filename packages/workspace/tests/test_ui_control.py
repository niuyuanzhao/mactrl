"""The ``webui`` MCP over real loopback HTTP: what pages are asked, and what the agent is told."""

from __future__ import annotations

import asyncio
import json

import pytest

from mpworkspace import ui_control
from mpworkspace.bundles import RESERVED_CORE_PATHS

from test_wave8_reading_wire import _serve, _write

_MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


async def _rpc(server, method: str, params: dict | None = None) -> dict:
    code, body = await server.call(
        "/mcp/webui", {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, headers=_MCP_HEADERS,
    )
    assert code == 200, body
    return body["result"]


async def _tool(server, name: str, **arguments) -> dict:
    result = await _rpc(server, "tools/call", {"name": name, "arguments": arguments})
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


class _Page:
    """A browser page: it reads the stream and answers as ``entries/ui-control.js`` does."""

    def __init__(self, server, stream, surface: str, **state) -> None:
        self.server, self.stream, self.surface = server, stream, surface
        self.state = {"device": "iPhone", "visible": True, "idle": 1.0, "views": ["terminal"], "file": None, **state}
        self.seen: list[dict] = []

    async def reply(self, request_id: str, **outcome) -> dict:
        code, body = await self.server.call(
            "/api/ui/reply", {"id": request_id, "surface": self.surface, "done": True, **self.state, **outcome},
        )
        assert code == 200, body
        return body

    async def answer(self, op: str, **outcome) -> dict:
        while True:
            _, event = await self.stream.next()
            if event["kind"] == "ui" and event["op"] == op:
                self.seen.append(event)
                await self.reply(event["id"], **outcome)
                return event

    async def pending(self) -> dict | None:
        return (await self.server.call(f"/api/ui/pending?surface={self.surface}"))[1]["show"]


@pytest.fixture(autouse=True)
def _quick(monkeypatch) -> None:
    monkeypatch.setattr(ui_control, "ACK_SECONDS", 0.3)
    monkeypatch.setattr(ui_control, "STATE_SECONDS", 0.5)
    monkeypatch.setattr(ui_control, "SHOW_SECONDS", 1.0)


def test_mcp_lists_the_tools_and_loads_show_up_front(tmp_path):
    async def run():
        async with _serve(tmp_path) as server:
            hello = await _rpc(server, "initialize", {"protocolVersion": "2025-06-18"})
            assert hello["serverInfo"]["name"] == "webui" and "shown_on" in hello["instructions"]
            tools = {tool["name"]: tool for tool in (await _rpc(server, "tools/list"))["tools"]}
            assert set(tools) == {"show", "screen", "go", "close"}
            assert [name for name, tool in tools.items() if (tool.get("_meta") or {}).get("anthropic/alwaysLoad")] == ["show"]

    asyncio.run(run())
    assert {"/mcp/webui", "/api/ui/reply", "/api/ui/pending"} <= RESERVED_CORE_PATHS


def test_show_opens_tabs_and_names_the_device_that_displayed_it(tmp_path):
    async def run():
        async with _serve(tmp_path) as server:
            figure = _write(tmp_path / "out" / "figure.png", b"png")
            paper = _write(server.docs / "papers" / "a.pdf", b"%PDF")
            phone = _Page(server, await server.watch(), "phone", views=["preview"])
            result, event = await asyncio.gather(
                _tool(server, "show", paths=[str(paper), str(figure)], page=3), phone.answer("show", shown=True),
            )
            # A file below the document root keeps the key the file browser uses: one file, one tab.
            assert (event["rel"], event["name"], event["page"]) == ("papers/a.pdf", "a.pdf", 3) and "line" not in event
            assert result["ok"] and result["open_tabs"] == [str(paper.resolve()), str(figure.resolve())]
            assert [row["device"] for row in result["shown_on"]] == ["iPhone"]
            assert result["summary"] == "a.pdf is on screen on iPhone."
            _, listed = await server.call("/api/preview/open")
            assert [item["rel"] for item in listed["items"]] == ["papers/a.pdf", f"abs:{figure.resolve()}"]
            # The user has it in front of them: no other page brings it up again.
            assert await phone.pending() is None
            assert await _Page(server, None, "tablet").pending() is None

    asyncio.run(run())


def test_show_waits_for_a_page_that_is_still_loading(tmp_path):
    async def run():
        async with _serve(tmp_path) as server:
            figure = _write(tmp_path / "slow.pdf", b"%PDF")
            page = _Page(server, await server.watch(), "phone")

            async def slow():
                event = await page.answer("show", done=False)
                await asyncio.sleep(0.5)  # Longer than the time allowed for a first sign of life.
                await page.reply(event["id"], shown=True)

            result, _ = await asyncio.gather(_tool(server, "show", paths=[str(figure)]), slow())
            assert [row["device"] for row in result["shown_on"]] == ["iPhone"] and "not_shown_on" not in result

    asyncio.run(run())


def test_nobody_looking_is_reported_and_the_next_page_picks_it_up(tmp_path):
    async def run():
        async with _serve(tmp_path) as server:
            figure = _write(tmp_path / "figure.png", b"png")
            hidden = _Page(server, await server.watch(), "phone", visible=False)
            result, event = await asyncio.gather(
                _tool(server, "show", paths=[str(figure)]), hidden.answer("show", reason="hidden"),
            )
            assert result["shown_on"] == [] and result["not_shown_on"] == [{"device": "iPhone", "why": "hidden"}]
            assert "NOT confirmed on any screen: no page is in front of the user" in result["summary"]
            waiting = await hidden.pending()
            assert waiting == {"id": event["id"], "op": "show", "rel": f"abs:{figure.resolve()}", "name": "figure.png"}
            hidden.state["visible"] = True
            await hidden.reply(event["id"], shown=True)
            assert await hidden.pending() is None
            state, _ = await asyncio.gather(_tool(server, "screen"), hidden.answer("state"))
            assert state["last_show"]["shown_on"] == ["iPhone"] and state["last_show"]["user_was_there"] is True

    asyncio.run(run())


def test_an_unattended_monitor_does_not_count_as_seen(tmp_path):
    async def run():
        async with _serve(tmp_path) as server:
            figure = _write(tmp_path / "figure.png", b"png")
            monitor = _Page(server, await server.watch(), "mac", device="Mac", idle=3000.0)
            result, _ = await asyncio.gather(
                _tool(server, "show", paths=[str(figure)]), monitor.answer("show", shown=True),
            )
            assert "nobody has used that page for 50 min" in result["summary"]
            assert await monitor.pending() is None
            assert (await _Page(server, None, "phone").pending())["name"] == "figure.png"

    asyncio.run(run())


def test_busy_user_gets_a_button_and_pages_that_never_answer_are_counted(tmp_path):
    async def run():
        async with _serve(tmp_path) as server:
            figure = _write(tmp_path / "figure.png", b"png")
            phone = _Page(server, await server.watch(), "phone")
            await server.watch()
            result, event = await asyncio.gather(
                _tool(server, "show", paths=[str(figure)]), phone.answer("show", reason="busy"),
            )
            assert result["silent_pages"] == 1 and result["shown_on"] == []
            assert result["summary"] == "The user is busy on iPhone: figure.png waits behind a button there and is not displayed yet."
            # The page already offers it: coming back must not stack a second offer.
            assert await phone.pending() is None
            assert (await phone.reply(event["id"], shown=True))["ok"] is True
            assert (await phone.reply("unknown"))["ok"] is False

    asyncio.run(run())


def test_a_preview_in_its_own_window_answers_for_the_main_page(tmp_path):
    async def run():
        async with _serve(tmp_path) as server:
            figure = _write(tmp_path / "figure.png", b"png")
            main = _Page(server, await server.watch(), "main", device="Linux PC")
            own = _Page(server, await server.watch(), "own", device="Linux PC", detached=True, views=["preview"])
            result, *_ = await asyncio.gather(
                _tool(server, "show", paths=[str(figure)]), main.answer("show", reason="popped"), own.answer("show", reason="hidden"),
            )
            assert result["not_shown_on"] == [{"device": "Linux PC", "why": "hidden"}]
            # The window went away while hidden: the main page gets the file once its preview is back.
            assert (await main.pending())["name"] == "figure.png"
            result, *_ = await asyncio.gather(
                _tool(server, "show", paths=[str(figure)]), main.answer("show", reason="popped"), own.answer("show", shown=True),
            )
            assert [row["window"] for row in result["shown_on"]] == ["separate preview window"] and "not_shown_on" not in result

    asyncio.run(run())


def test_pages_that_cannot_answer_are_not_called_absent(tmp_path):
    async def run():
        async with _serve(tmp_path) as server:
            await server.watch()
            result = await _tool(server, "show", paths=[str(_write(tmp_path / "figure.png", b"png"))])
            assert result["silent_pages"] == 1 and "1 connected page(s) did not answer" in result["summary"]
            assert "no page is in front" not in result["summary"]

    asyncio.run(run())


def test_pending_show_expires(tmp_path, monkeypatch):
    async def run():
        async with _serve(tmp_path) as server:
            figure = _write(tmp_path / "figure.png", b"png")
            await _tool(server, "show", paths=[str(figure)])
            page = _Page(server, None, "phone")
            assert await page.pending() is not None
            monkeypatch.setattr(ui_control, "PENDING_SECONDS", -1.0)
            assert await page.pending() is None

    asyncio.run(run())


def test_refusals_say_why(tmp_path):
    async def run():
        async with _serve(tmp_path) as server:
            good = _write(tmp_path / "good.png", b"png")
            for path, why in (("figure.png", "absolute path"), (str(tmp_path / "missing.png"), "not an existing file"),
                              (str(tmp_path), "not an existing file")):
                result = await _tool(server, "show", paths=[path])
                assert result["ok"] is False and why in result["errors"][0]["error"] and "showing" not in result
            mixed = await _tool(server, "show", paths=[str(tmp_path / "missing.png"), str(good)])
            assert mixed["ok"] is False and mixed["showing"] == str(good.resolve())
            assert "1 to 20" in (await _tool(server, "show", paths=[]))["error"]
            assert "view must be one of" in (await _tool(server, "go", view="desktop"))["error"]
            assert (await _tool(server, "go"))["ok"] is False
            code, _ = await server.call("/api/ui/reply", {"id": "x", "surface": "s", "done": True, "unknown": 1})
            assert code == 400

    asyncio.run(run())


def test_screen_go_and_close(tmp_path):
    async def run():
        async with _serve(tmp_path) as server:
            figure = _write(tmp_path / "figure.png", b"png")
            phone = _Page(server, await server.watch(), "phone", views=["explainer"])
            asleep = _Page(server, await server.watch(), "mac", device="Mac", visible=False)
            moved, event, _ = await asyncio.gather(
                _tool(server, "go", view="explainer"), phone.answer("go"), asleep.answer("go"),
            )
            assert event["view"] == "explainer" and [row["device"] for row in moved["moved"]] == ["iPhone"]
            stuck, *_ = await asyncio.gather(_tool(server, "go", view="files"), phone.answer("go"), asleep.answer("go"))
            assert stuck["ok"] is False and stuck["moved"] == []
            await asyncio.gather(
                _tool(server, "show", paths=[str(figure)]), phone.answer("show", shown=True), asleep.answer("show", reason="hidden"),
            )
            state, *_ = await asyncio.gather(_tool(server, "screen"), phone.answer("state"), asleep.answer("state"))
            assert [row["device"] for row in state["on_screen"]] == ["iPhone"]
            assert [row["device"] for row in state["in_background"]] == ["Mac"]
            assert state["open_tabs"] == [str(figure.resolve())] and state["silent_pages"] == 0
            closed = await _tool(server, "close", paths=[str(figure)])
            assert closed == {"ok": True, "closed": [str(figure.resolve())]} and figure.exists()
            assert (await _tool(server, "close", paths=[str(tmp_path / "other.png")]))["ok"] is False

    asyncio.run(run())


def test_go_selects_the_terminal_window(tmp_path):
    async def run():
        async with _serve(tmp_path) as server:
            asked: list[int] = []

            async def select(index: int):
                asked.append(index)
                return 200, {"ok": index == 3, "why": "can't find window"}

            server.app.settings["workspace_ui"]._select_window = select
            assert await _tool(server, "go", window=3) == {"ok": True, "window": 3}
            assert "can't find window" in (await _tool(server, "go", window=9))["error"]
            assert asked == [3, 9]

    asyncio.run(run())
