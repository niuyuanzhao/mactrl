"""Personal memory page: a thin adapter over the operations the Claude integration offers for its store."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
import pkgutil
import sqlite3
from typing import Any

from mpworkspace.control_panel.common import MSG, PanelReply, bad_request, fail, ok

CHANGES = ("save", "retire", "restore", "purge", "undo", "names", "skill", "settle")


class MemoryPanel:
    """Runs ``call(operation, given)`` of the configured entry point off the event loop, one change at a time."""

    def __init__(self, entrypoint: str | None, *, call: Callable[[str, Mapping[str, Any]], dict[str, Any]] | None = None) -> None:
        self._entrypoint = entrypoint
        self._call = call
        self._lock = asyncio.Lock()

    async def overview(self) -> PanelReply:
        """Return scopes, active and retired entries and skills, and recent changes; ``ready`` is false without a store."""
        return await self._run("overview", {})

    async def item(self, query: Mapping[str, list[str]]) -> PanelReply:
        """Return one entry in full, or one file of a skill."""
        item = (query.get("id") or [""])[0]
        if not item:
            return bad_request(MSG.message("memory.missing"))
        return await self._run("item", {"id": item, "file": (query.get("file") or [""])[0]})

    def change(self, operation: str) -> Callable[[dict[str, Any]], Awaitable[PanelReply]]:
        """Return the handler of one change; it answers with the new overview."""
        async def handle(payload: dict[str, Any]) -> PanelReply:
            async with self._lock:
                return await self._run(operation, payload)

        return handle

    async def _run(self, operation: str, given: Mapping[str, Any]) -> PanelReply:
        if self._call is None:
            try:
                self._call = pkgutil.resolve_name(self._entrypoint) if self._entrypoint else None
            except (ImportError, AttributeError):
                pass
            if self._call is None:
                return ok({"ready": False})
        try:
            return ok(await asyncio.to_thread(self._call, operation, given))
        except ValueError as exc:
            code, fields = getattr(exc, "code", None), getattr(exc, "fields", {})
            if code == "private":
                fields = {"kind": MSG.message(f"memory.private.{str(fields['kind']).split()[-1]}")}
            detail = MSG.message(f"memory.{code}", **fields) if code else str(exc)
            if code not in ("changed", "skill_restore_conflict"):
                return bad_request(detail)
            return fail(409, code, detail, state=(await self._run("overview", {})).body)
        except (OSError, RuntimeError, sqlite3.Error) as exc:
            return fail(503, "memory_unavailable", MSG.message("memory.unavailable", why=str(exc)[:200]))
