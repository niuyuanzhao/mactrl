"""Compatibility re-export of ``mpcompute.lean`` two-run snippet verifier and LSP goal client."""

from __future__ import annotations

from mpcompute.lean import (
    STANDARD_AXIOMS,
    LeanLspClient,
    LeanSnippetVerifier,
    discover_lean_paths,
    find_lean_executable,
    lean_code_mask,
    split_import_header,
)

__all__ = [
    "STANDARD_AXIOMS",
    "LeanLspClient",
    "LeanSnippetVerifier",
    "discover_lean_paths",
    "find_lean_executable",
    "lean_code_mask",
    "split_import_header",
]
