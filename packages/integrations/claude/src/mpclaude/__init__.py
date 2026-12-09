"""Opt-in Claude settings, MCP and session adapters."""

from .mcp import McpRegistryReconciler
from .select import ClaudeSelectBackend, NewSession, OpenShell, PanelRow, PanelSpec, PanelView, tmux_context_is_live
from .settings import OutsideKeysError, SettingsDeclaration, SettingsReconciler
from .supervisor import SessionSupervisor

__all__ = [
    "ClaudeSelectBackend", "McpRegistryReconciler", "NewSession", "OpenShell", "OutsideKeysError",
    "PanelRow", "PanelSpec", "PanelView", "SessionSupervisor", "SettingsDeclaration", "SettingsReconciler",
    "tmux_context_is_live",
]
