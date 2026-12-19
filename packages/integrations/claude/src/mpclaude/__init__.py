"""Opt-in Claude settings, MCP and session adapters."""

from __future__ import annotations

import importlib
from typing import Any

_EXPORTS: dict[str, tuple[str, str]] = {
    "McpRegistryReconciler": (".mcp", "McpRegistryReconciler"),
    "OutsideKeysError": (".settings", "OutsideKeysError"),
    "SessionSupervisor": (".supervisor", "SessionSupervisor"),
    "SettingsDeclaration": (".settings", "SettingsDeclaration"),
    "SettingsReconciler": (".settings", "SettingsReconciler"),
}

__all__ = [
    "McpRegistryReconciler", "OutsideKeysError", "SessionSupervisor",
    "SettingsDeclaration", "SettingsReconciler",
]


def __getattr__(name: str) -> Any:
    """Lazily import one public export on first access (PEP 562) and cache it in the module globals."""
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(importlib.import_module(module_name, __name__), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """List loaded globals plus the lazily importable public exports."""
    return sorted(set(globals()) | set(__all__))
