"""``python -m mpcanvas.mcp_server`` as a real stdio subprocess driven by the official MCP client."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from mpcanvas import mcp_server

EXPECTED = {"canvas_status", "canvas_get", "canvas_download_file", "canvas_write", "canvas_upload_file", "canvas_graphql"}


def _run(kit, scenario) -> None:
    async def main() -> None:
        params = StdioServerParameters(command=kit.python, args=["-B", "-m", "mpcanvas.mcp_server"], env=kit.env())
        with open(os.devnull, "w") as quiet:
            async with stdio_client(params, errlog=quiet) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    init = await session.initialize()
                    await scenario(session, init)

    asyncio.run(asyncio.wait_for(main(), timeout=60))


async def _call(session, kit, name: str, args: dict) -> dict:
    result = await session.call_tool(name, args)
    text = "".join(getattr(c, "text", "") for c in result.content)
    assert kit.token not in text
    return json.loads(text)


def test_server_lists_exactly_the_six_tools_with_safe_schemas(isolated_home, kit):
    async def scenario(session, init):
        assert init.server_info.name == "canvas"
        assert "never read the token directory" in (init.instructions or "")
        tools = {t.name: t for t in (await session.list_tools()).tools}
        assert set(tools) == EXPECTED
        for tool in tools.values():
            props = set((tool.input_schema or {}).get("properties", {}))
            assert not props & {"token", "api_token", "authorization", "approval_token", "save_to", "overwrite"}, tool.name
        assert set(tools["canvas_download_file"].input_schema["properties"]) == {"dest_name", "file_id", "course_id", "url"}
        assert tools["canvas_get"].annotations.read_only_hint is True
        assert tools["canvas_write"].annotations.destructive_hint is True

    _run(kit, scenario)


def test_permission_rules_partition_the_served_tools(isolated_home, kit):
    """Native ask gating: every served tool is in exactly one of the allow (read) / ask (write) rule sets."""
    async def scenario(session, _init):
        served = {f"mcp__canvas__{t.name}" for t in (await session.list_tools()).tools}
        reads, writes = set(mcp_server.READ_TOOL_RULES), set(mcp_server.WRITE_TOOL_RULES)
        assert reads | writes == served and not reads & writes
        assert writes == {"mcp__canvas__canvas_write", "mcp__canvas__canvas_upload_file", "mcp__canvas__canvas_graphql"}

    _run(kit, scenario)


def test_read_tools_and_contained_no_overwrite_downloads(enrolled, fake_canvas, kit, tmp_path):
    downloads = Path(os.environ["CANVAS_API_DOWNLOAD_DIR"])

    async def scenario(session, _init):
        st = await _call(session, kit, "canvas_status", {"verify": True})
        assert st["ok"] and st["verified"] and st["user_id"] == 4242
        pg = await _call(session, kit, "canvas_get", {"path": "/api/v1/courses", "params": {"include[]": ["term"]},
                                                       "paginate": True})
        assert pg["pages"] == 2 and pg["count"] == 2 and pg["data"][0]["inc"] == ["term"]
        for bad in ("../escape.pdf", "/tmp/escape.pdf"):
            res = await _call(session, kit, "canvas_download_file", {"dest_name": bad, "file_id": 301})
            assert res["ok"] is False and res["code"] == "bad_dest"
        first = await _call(session, kit, "canvas_download_file", {"dest_name": "sub/lab1.pdf", "file_id": 301})
        second = await _call(session, kit, "canvas_download_file", {"dest_name": "sub/lab1.pdf", "file_id": 301})
        assert first["ok"] and first["sha256"] == hashlib.sha256(kit.pdf).hexdigest()
        assert Path(first["path"]) == (downloads / "sub" / "lab1.pdf").resolve()
        assert second["ok"] is False and second["code"] == "exists"
        blocked = await _call(session, kit, "canvas_get", {"path": "/api/v1/users/self/tokens"})
        assert blocked == {"ok": False, "code": "blocked_path",
                           "error": "token/auth management endpoints are blocked by canvas-api policy"}

    _run(kit, scenario)
    assert fake_canvas.s3_auth == [None]
    assert not (tmp_path / "escape.pdf").exists()


def test_write_tools_perform_real_writes(enrolled, fake_canvas, kit, tmp_path):
    src = tmp_path / "fixed.pdf"
    src.write_bytes(b"%PDF-1.7\nUPLOAD17")

    async def scenario(session, _init):
        wr = await _call(session, kit, "canvas_write", {
            "method": "PUT", "path": "/api/v1/courses/1001/assignments/10/submissions/99",
            "body": {"submission[posted_grade]": "95"}, "body_format": "form"})
        assert wr["ok"] and wr["data"]["grade"] == "95"
        bad = await _call(session, kit, "canvas_write", {"method": "GET", "path": "/api/v1/courses"})
        assert bad["code"] == "bad_method"
        up = await _call(session, kit, "canvas_upload_file", {"endpoint": "/api/v1/folders/55/files",
                                                              "local_path": str(src), "on_duplicate": "overwrite"})
        assert up["ok"] and up["file_id"] == 777 and "url" not in up and "SHOULD_NOT_LEAK" not in json.dumps(up)
        gql = await _call(session, kit, "canvas_graphql", {"query": "mutation { postAssignmentGrades }",
                                                           "variables": {"id": "10"}})
        assert gql["ok"] and gql["data"]["echo_vars"] == {"id": "10"}

    _run(kit, scenario)
    assert fake_canvas.confirm_methods == ["GET"] and fake_canvas.s3_auth == [None]
    assert ("PUT", "/api/v1/courses/1001/assignments/10/submissions/99") in fake_canvas.requests


def test_unconfigured_store_returns_actionable_json(isolated_home, kit):
    async def scenario(session, _init):
        st = await _call(session, kit, "canvas_status", {})
        assert st["configured"] is False and "canvas-api set-token" in st["hint"]
        res = await _call(session, kit, "canvas_get", {"path": "/api/v1/courses"})
        assert res["ok"] is False and res["code"] == "not_configured"

    _run(kit, scenario)
