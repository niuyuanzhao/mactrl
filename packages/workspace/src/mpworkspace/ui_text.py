"""User-visible server strings: the workspace message catalog (legacy wording, UI language pending).

Messages live in this package's ``messages.json``, grouped by the prefixes ``auth.``, ``files.``,
``term.`` and ``read.``; code, logs, reason codes and status codes stay English.
"""

from __future__ import annotations

from mpcore.catalog import MessageCatalog

CATALOG = MessageCatalog("mpworkspace")


def ui_text(key: str, **values: object) -> str:
    """Render one catalog message (KeyError for an unknown key)."""
    return CATALOG.message(key, **values)
