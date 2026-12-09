"""Offline stdio MCP worker fixture for real protocol and actor lifecycle tests."""
import asyncio
import json
import os

from mcp import types
from mcp.server.lowlevel.server import Server
from mcp.server.stdio import stdio_server

active = 0
sequence = 0


async def list_tools(ctx, params):
    return types.ListToolsResult(tools=[types.Tool(name=n, inputSchema={"type": "object", "properties": {}})
                                        for n in ("echo", "crash")])


async def call_tool(ctx, params):
    global active, sequence
    if params.name == "crash":
        os._exit(17)
    active += 1
    sequence += 1
    seq = sequence
    await asyncio.sleep(0.05)
    payload = {"account": os.environ.get("COLAB_ACCOUNT"), "home": os.environ.get("HOME"),
               "adc": os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"), "active": active, "sequence": seq}
    active -= 1
    return types.CallToolResult(content=[types.TextContent(text=json.dumps(payload)),
                                         types.ImageContent(type="image", data="YWJj", mimeType="image/png")],
                                structuredContent=payload, _meta={"fixture": True})


async def main():
    server = Server("offline-fixture", on_list_tools=list_tools, on_call_tool=call_tool)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
