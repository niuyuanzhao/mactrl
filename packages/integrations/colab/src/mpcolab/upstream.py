"""Load the installed upstream colab_cli_mcp server module under the current MCP SDK."""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace


def install_fastmcp_alias() -> None:
    """Expose MCPServer as `mcp.server.fastmcp.FastMCP` when the SDK no longer ships fastmcp.

    Carried shim for colab_cli_mcp 0.1.x, which still imports FastMCP. Remove it
    once upstream imports `mcp.server.mcpserver.MCPServer` directly.
    """
    try:
        import mcp.server.fastmcp  # noqa: F401
    except ImportError:
        from mcp.server.mcpserver import MCPServer
        sys.modules["mcp.server.fastmcp"] = SimpleNamespace(FastMCP=MCPServer)


def upstream_server() -> ModuleType:
    """Import and return `colab_cli_mcp.server`; importing registers tools without authenticating."""
    install_fastmcp_alias()
    from colab_cli_mcp import server
    return server
