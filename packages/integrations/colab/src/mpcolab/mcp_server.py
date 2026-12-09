"""The single public `colab` MCP server (`python -m mpcolab.mcp_server`, stdio).

Upstream tools are listed from the installed colab_cli_mcp catalog. Local
notebook/footprint tools run in this process; every remote tool runs in the
child worker bound to one numbered slot. The registry is re-read on every
request, so slots connected later appear without reconnecting the client.
"""

from __future__ import annotations

import asyncio
import sys

from .slots import AccountError, load_registry

SERVER_NAME = "colab"
# Claude Code permission rule that allows every tool of this server.
PERMISSION_RULE = f"mcp__{SERVER_NAME}__*"


async def serve() -> None:
    from mcp import types
    from mcp.server.lowlevel.server import Server
    from mcp.server.stdio import stdio_server

    from .dispatch import Dispatcher
    from .upstream import upstream_server

    upstream = upstream_server().mcp
    dispatcher = Dispatcher(load_registry(), await upstream.list_tools(), local_call=upstream.call_tool)

    async def list_tools(ctx, params):
        # Slot connection is configuration, not a new MCP server.
        dispatcher.registry = await asyncio.to_thread(load_registry)
        return types.ListToolsResult(tools=dispatcher.tools())

    async def call_tool(ctx, params):
        dispatcher.registry = await asyncio.to_thread(load_registry)
        return await dispatcher.call(params.name, params.arguments, input_responses=params.input_responses,
                                     request_state=params.request_state, meta=params.meta)

    server = Server(SERVER_NAME, on_list_tools=list_tools, on_call_tool=call_tool)
    try:
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())
    finally:
        await dispatcher.close()


def main() -> int:
    try:
        asyncio.run(serve())
    except AccountError as exc:
        print(f"{SERVER_NAME}: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
