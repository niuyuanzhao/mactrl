"""Optional transcript indexing, session discovery and preview matching."""

from .preview import PreviewMatcher
from .sessions import SessionLocator
from .store import TranscriptPort, TranscriptStore, TranscriptTurn
from .tail import TailScanResult, scan_tail_jsonl
from .view import TranscriptView

__all__ = [
    "PreviewMatcher", "SessionLocator", "TailScanResult", "TranscriptPort", "TranscriptStore",
    "TranscriptTurn", "TranscriptView", "scan_tail_jsonl",
]
