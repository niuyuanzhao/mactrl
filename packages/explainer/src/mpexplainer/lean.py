"""Compatibility re-export of ``mpcompute.lean`` file-level Lean 4 declaration checker."""

from __future__ import annotations

from mpcompute.lean import (
    LeanChecker,
    LeanCheckResult,
    _ALLOWED_AXIOMS,
    _canonical_name,
    _check_axiom_reports,
    _skip_header_trivia,
)

__all__ = [
    "LeanCheckResult",
    "LeanChecker",
    "_ALLOWED_AXIOMS",
    "_canonical_name",
    "_check_axiom_reports",
    "_skip_header_trivia",
]
