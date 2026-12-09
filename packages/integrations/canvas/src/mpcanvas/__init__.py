"""Opt-in managed Canvas LMS integration: private token store, REST client, CLI, MCP server and guard hook.

Import concrete modules (``mpcanvas.client``, ``mpcanvas.cli``, ``mpcanvas.mcp_server``,
``mpcanvas.guard_hook``); the package root stays import-free so the PreToolUse guard hook
starts without loading the HTTP stack.
"""
