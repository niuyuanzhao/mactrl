"""Opt-in optional bundle protocol and route-isolation checks for workspace core."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import re
from typing import Any, Protocol, runtime_checkable

from tornado import web

from mpworkspace.config import WorkspaceConfig
from mpworkspace.handler_base import json_route

RESERVED_CORE_PATHS: frozenset[str] = frozenset({
    "/",
    "/login",
    "/logout",
    "/apps",
    "/api/version",
    "/api/capabilities",
    "/api/ui/prefs",
    "/api/ui/pending",
    "/api/ui/reply",
    "/mcp/webui",
    "/static",
    "/api/files",
    "/api/list",
    "/api/file",
    "/api/upload",
    "/api/folders",
    "/api/diag/exit",
    "/api/preview/stat",
    "/api/preview/open",
    "/api/read",
    "/api/read/watch",
    "/api/tmux/windows",
    "/api/tmux/select",
    "/api/tmux/menu",
    "/api/sessions",
    "/api/sessions/new",
    "/api/sessions/reattach",
    "/api/systerm/panel",
    "/api/systerm/reset",
    "/api/refit",
    "/api/term/file",
    "/api/term/math",
    "/api/code/owner",
    "/ws",
    "/ws/sys",
})


@dataclass(frozen=True)
class BundleContext:
    """Narrow composition-root view passed to enabled optional workspace bundles."""

    config: WorkspaceConfig
    base_handler: type[web.RequestHandler]
    route_factory: Callable[..., type[web.RequestHandler]] = json_route


@runtime_checkable
class OptionalBundle(Protocol):
    """Contract implemented by opt-in workspace feature bundles."""

    name: str

    def routes(self, context: BundleContext) -> Sequence[tuple]:
        """Return Tornado route specs subclassing context.base_handler."""

    def close(self) -> None:
        """Release bundle-owned resources cleanly during application teardown."""


_PREFIX_EXEMPT_PATHS = frozenset({"/", "/ws"})
_PREFIX_PROBE_SEGMENTS = ("__probe__", "x")


def _is_reserved_pattern(pattern: str) -> bool:
    """Report whether a route regex can match any reserved core path or reserved core sub-path."""
    try:
        compiled = re.compile(f"^(?:{pattern})$")
    except re.error as exc:
        raise ValueError(f"Invalid optional route regex {pattern!r}: {exc}") from None
    normalized = pattern.rstrip("$").lstrip("^")
    for reserved in RESERVED_CORE_PATHS:
        # Semantic check: the compiled regex itself must not accept the reserved path.
        if compiled.fullmatch(reserved):
            return True
        if reserved in _PREFIX_EXEMPT_PATHS:
            continue
        if any(compiled.fullmatch(f"{reserved}/{segment}") for segment in _PREFIX_PROBE_SEGMENTS):
            return True
        # Lexical check: literal sub-paths of a reserved route stay reserved for core.
        if normalized.startswith(reserved + "/") or normalized.startswith(reserved + "("):
            return True
    return False


def validate_bundle_routes(
    bundle_name: str,
    routes: Sequence[tuple],
    *,
    base_handler: type[web.RequestHandler],
    claimed_patterns: set[str],
) -> list[tuple]:
    """Validate optional routes so they cannot shadow core paths or bypass BaseHandler."""
    if not isinstance(bundle_name, str) or not bundle_name or bundle_name != bundle_name.strip():
        raise ValueError("Bundle name must be nonempty with no surrounding whitespace.")
    validated: list[tuple] = []
    for entry in routes:
        if not isinstance(entry, tuple) or len(entry) not in {2, 3}:
            raise ValueError(f"Bundle '{bundle_name}' route must be a 2- or 3-tuple.")
        pattern, handler_cls = entry[0], entry[1]
        if not isinstance(pattern, str) or not pattern.startswith("/"):
            raise ValueError(f"Bundle '{bundle_name}' route pattern must start with '/'.")
        if not isinstance(handler_cls, type) or not issubclass(handler_cls, base_handler):
            raise TypeError(f"Bundle '{bundle_name}' handler for '{pattern}' must subclass BaseHandler.")
        if getattr(handler_cls, "_public", False):
            raise ValueError(f"Bundle '{bundle_name}' handler for '{pattern}' may not bypass workspace auth.")
        if _is_reserved_pattern(pattern):
            raise ValueError(f"Bundle '{bundle_name}' may not shadow core route '{pattern}'.")
        if pattern in claimed_patterns:
            raise ValueError(f"Duplicate optional route pattern '{pattern}'.")
        if len(entry) == 3 and not isinstance(entry[2], dict):
            raise TypeError(f"Bundle '{bundle_name}' route kwargs for '{pattern}' must be a dict.")
        claimed_patterns.add(pattern)
        validated.append(entry)
    return validated
