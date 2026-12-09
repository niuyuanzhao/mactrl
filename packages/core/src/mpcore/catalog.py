"""Per-package user-facing message catalogs.

Display strings shown in the browser or the Claude CLI live in a package's ``messages.json``
(``{"messages": {key: template}}``); code, logs, reason codes and status codes stay in English.
Each package builds one ``MessageCatalog`` and renders through it, so no package re-implements loading.
"""

from __future__ import annotations

from importlib import resources
import json
import threading
from typing import Any


class MessageCatalog:
    """Lazily loaded, validated ``messages.json`` catalog of one installed package."""

    def __init__(self, package: str, resource: str = "messages.json") -> None:
        if not package or not resource:
            raise ValueError("package and resource must be non-empty")
        self._package = package
        self._resource = resource
        self._messages: dict[str, str] | None = None
        self._lock = threading.Lock()

    def _load(self) -> dict[str, str]:
        with self._lock:
            if self._messages is None:
                text = resources.files(self._package).joinpath(self._resource).read_text(encoding="utf-8")
                messages = json.loads(text).get("messages")
                if not isinstance(messages, dict) or not all(
                    isinstance(k, str) and isinstance(v, str) for k, v in messages.items()
                ):
                    raise ValueError(f"{self._package}/{self._resource} must map message keys to strings")
                self._messages = messages
            return self._messages

    def keys(self) -> frozenset[str]:
        """All message keys in the catalog."""
        return frozenset(self._load())

    def message(self, key: str, **fields: Any) -> str:
        """Render one message; KeyError for an unknown key or a missing format field."""
        return self._load()[key].format(**fields)
