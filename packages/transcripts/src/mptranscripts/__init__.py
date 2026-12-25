"""Optional transcript indexing, session discovery and preview matching.

Names are loaded on first use, so that a hook process reading a session file does not pay for the index.
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .own_messages import OwnMessage, own_messages_since_compaction
    from .preview import PreviewMatcher
    from .rows import TranscriptTurn
    from .sessions import SessionLocator
    from .store import TranscriptHit, TranscriptPort, TranscriptStore
    from .tail import TailScanResult, scan_tail_jsonl
    from .view import TranscriptView

__all__ = [
    "OwnMessage", "PreviewMatcher", "SessionLocator", "TailScanResult", "TranscriptHit", "TranscriptPort",
    "TranscriptStore", "TranscriptTurn", "TranscriptView", "own_messages_since_compaction", "scan_tail_jsonl",
]
_MODULES = {
    "own_messages": ("OwnMessage", "own_messages_since_compaction"),
    "preview": ("PreviewMatcher",),
    "rows": ("TranscriptTurn",),
    "sessions": ("SessionLocator",),
    "store": ("TranscriptHit", "TranscriptPort", "TranscriptStore"),
    "tail": ("TailScanResult", "scan_tail_jsonl"),
    "view": ("TranscriptView",),
}


def __getattr__(name: str) -> Any:
    for module, names in _MODULES.items():
        if name in names:
            return getattr(import_module(f".{module}", __name__), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
