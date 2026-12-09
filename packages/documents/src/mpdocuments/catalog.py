"""User-facing message catalog (``messages.json``): text shown in the browser and the Claude CLI lives here.

Code, logs, reason codes, and status codes stay in English; only display strings come from the catalog.
"""

from __future__ import annotations

from typing import Any

from mpcore.catalog import MessageCatalog

_CATALOG = MessageCatalog("mpdocuments")


def message(key: str, **fields: Any) -> str:
    """Render a catalog message; KeyError for an unknown key or a missing format field."""
    return _CATALOG.message(key, **fields)
