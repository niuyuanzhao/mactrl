"""ConceptExplain / ConceptKnowledge MCP servers: launcher, legacy tool contracts, workspace wire shapes."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from mpexplainer import mcp_server

PYTHONPATH = os.pathsep.join(entry for entry in sys.path if entry and Path(entry).is_dir())
TICKET = "t" * 24


class _Workspace(BaseHTTPRequestHandler):
    calls: list[tuple[str, str, object]] = []
    concept_reply: tuple[int, object] = (200, {})

    def _reply(self, status: int, body: object) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler name
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.calls.append(("POST", self.path, body))
        if self.path == mcp_server.CONCEPT_PATH:
            self._reply(*self.concept_reply)
        elif self.path in ("/api/kb/rag", "/api/kb/memory"):
            self._reply(200, {"ok": True, "echo": body})
        else:
            self._reply(404, {"error": "missing"})

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler name
        url = urlsplit(self.path)
        self.calls.append(("GET", url.path, parse_qs(url.query)))
        self._reply(200, {"ok": True, "note": parse_qs(url.query)["target"][0]})

    def log_message(self, *args: object) -> None:
        return


@pytest.fixture
def workspace():
    _Workspace.calls = []
    _Workspace.concept_reply = (200, {"ok": True, "status": "accepted", "code": "accepted",
                                      "ticket": TICKET, "quote": "user text"})
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Workspace)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


async def _session(kind: str, base: str, calls: list[tuple[str, dict]]):
    env = {**os.environ, "PYTHONPATH": PYTHONPATH, "WORKSPACE_MCP_BASE_URL": base, "CLAUDE_CODE_SESSION_ID": "sess-9"}
    params = StdioServerParameters(command=sys.executable, args=["-P", "-m", "mpexplainer.mcp_server", kind], env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            tools = await session.list_tools()
            results = [await session.call_tool(name, args) for name, args in calls]
    return init, tools, results


def _text(result) -> dict:
    return json.loads(result.content[0].text)


def test_explain_launcher_exposes_one_fieldless_tool_and_projects_codes(workspace):
    init, tools, results = asyncio.run(_session("explain", workspace, [
        ("handoff_concept_question", {}),
        ("handoff_concept_question", {"handoff_ticket": TICKET}),
    ]))
    assert init.server_info.name == "ConceptExplain"
    assert [tool.name for tool in tools.tools] == ["handoff_concept_question"]
    schema = tools.tools[0].input_schema
    assert set(schema["properties"]) == {"handoff_ticket"} and not schema.get("required")
    assert _text(results[0]) == {"ok": False, "code": "unsupported_no_invocation_ticket"}
    assert _text(results[1]) == {"ok": True, "code": "accepted", "status": "accepted"}
    assert _Workspace.calls == [("POST", mcp_server.CONCEPT_PATH, {"handoff_ticket": TICKET})]


def test_knowledge_launcher_exposes_legacy_tools_and_wire_shapes(workspace):
    init, tools, results = asyncio.run(_session("knowledge", workspace, [
        ("kb_query_user_context", {"query": "compactness"}),
        ("kb_ingest_discussion", {"title": "T", "summary": "S", "tags": ["a"]}),
        ("kb_get_note", {"target": "notes/a b.md"}),
    ]))
    assert init.server_info.name == "ConceptKnowledge"
    assert sorted(tool.name for tool in tools.tools) == ["kb_get_note", "kb_ingest_discussion", "kb_query_user_context"]
    assert _Workspace.calls[0] == ("POST", "/api/kb/rag", {"query": "compactness", "domain": "",
                                                           "include_profile": True, "top_k": 6})
    assert _Workspace.calls[1] == ("POST", "/api/kb/memory", {"title": "T", "content": "S", "domain": "", "tags": ["a"],
                                                              "kind": "insight", "source_id": "sess-9"})
    assert _Workspace.calls[2] == ("GET", "/api/kb/note", {"target": ["notes/a b.md"]})
    assert _text(results[2]) == {"ok": True, "note": "notes/a b.md"}


def _transport(status: int, body: object) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(body, bytes):
            return httpx.Response(status, content=body)
        return httpx.Response(status, json=body)
    return httpx.MockTransport(handler)


@pytest.mark.parametrize(("status", "body", "expected"), [
    (409, {"code": "dedup_matched_turn", "detail": "secret"}, {"ok": False, "code": "dedup_matched_turn", "status": 409}),
    (500, {"code": "Bad Code!"}, {"ok": False, "code": "endpoint_rejected", "status": 500}),
    (200, b"not json", {"ok": False, "code": "invalid_response"}),
    (200, ["list"], {"ok": False, "code": "invalid_response"}),
    (200, {"ok": True, "status": "leaked", "code": "x" * 70}, {"ok": True, "code": "unknown"}),
])
def test_concept_reply_projection_drops_everything_but_vetted_codes(status, body, expected):
    assert asyncio.run(mcp_server.post_concept("http://127.0.0.1:1", TICKET, transport=_transport(status, body))) == expected


def test_concept_unreachable_host_and_workspace_errors_are_explicit():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)
    assert asyncio.run(mcp_server.post_concept("http://127.0.0.1:1", TICKET, transport=httpx.MockTransport(refuse))) == {
        "ok": False, "code": "endpoint_unavailable"}
    out = asyncio.run(mcp_server.workspace_request("http://127.0.0.1:1", "POST", "/api/kb/memory", {},
                                                   transport=_transport(403, {"error": "writes disabled" * 100})))
    assert out["ok"] is False and out["status"] == 403 and len(out["error"]) == mcp_server.ERROR_BODY_LIMIT


def test_ticket_shape_gate_rejects_before_any_request():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    server = mcp_server.create_concept_explain_server(base="http://127.0.0.1:1", transport=httpx.MockTransport(handler))
    for bad in ("short", "bad ticket with spaces!!", "x" * 300):
        result = asyncio.run(server.call_tool("handoff_concept_question", {"handoff_ticket": bad}))
        assert json.loads(result.content[0].text)["code"] == "unsupported_no_invocation_ticket"
    assert seen == []


def test_session_id_resolution_prefers_explicit_then_env():
    assert mcp_server.session_id_from_env(" given ", {"CLAUDE_CODE_SESSION_ID": "env"}) == "given"
    assert mcp_server.session_id_from_env("", {"CLAUDE_SESSION_ID": "legacy"}) == "legacy"
    assert mcp_server.session_id_from_env("", {}) == ""
    assert mcp_server.base_url({"WORKSPACE_MCP_BASE_URL": "http://127.0.0.1:9/"}) == "http://127.0.0.1:9"


def test_launcher_rejects_unknown_server_kind(capsys):
    assert mcp_server.main(["other"]) == 2
    assert "usage" in capsys.readouterr().err


def test_explain_and_knowledge_console_entrypoints(monkeypatch, capsys):
    """P0-03: explain_main and knowledge_main exist, support --help, reject bad args, and dispatch stdio."""
    assert callable(mcp_server.explain_main)
    assert callable(mcp_server.knowledge_main)

    assert mcp_server.explain_main(["--help"]) == 0
    assert "explain-mcp-server" in capsys.readouterr().out
    assert mcp_server.knowledge_main(["--help"]) == 0
    assert "kb-mcp-server" in capsys.readouterr().out
    assert mcp_server.main(["--help"]) == 0
    assert "usage" in capsys.readouterr().out

    assert mcp_server.explain_main(["--bogus"]) == 2
    assert "usage" in capsys.readouterr().err
    assert mcp_server.knowledge_main(["--bogus"]) == 2
    assert "usage" in capsys.readouterr().err

    started: list[tuple[str, str]] = []

    class _FakeServer:
        def __init__(self, label: str) -> None:
            self._label = label

        def run(self, *, transport: str = "stdio") -> None:
            started.append((self._label, transport))

    monkeypatch.setattr(mcp_server, "create_concept_explain_server", lambda: _FakeServer("explain"))
    monkeypatch.setattr(mcp_server, "create_concept_knowledge_server", lambda: _FakeServer("knowledge"))

    assert mcp_server.explain_main([]) == 0
    assert mcp_server.knowledge_main([]) == 0
    assert started == [("explain", "stdio"), ("knowledge", "stdio")]
