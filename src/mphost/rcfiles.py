"""Managed marker blocks in user rc files (`# >>> name >>>` ... `# <<< name <<<`)."""

from __future__ import annotations

from collections.abc import Sequence


def strip_marker_blocks(text: str, markers: Sequence[str]) -> str:
    """Remove every block delimited by the named markers, marker lines included.

    Raises ValueError for a block that is opened but never closed, so a damaged
    file is reported instead of silently truncated.
    """
    begins = {f"# >>> {marker} >>>" for marker in markers}
    ends = {f"# <<< {marker} <<<" for marker in markers}
    out: list[str] = []
    skipping = False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if not skipping and stripped in begins:
            skipping = True
            continue
        if skipping:
            if stripped in ends:
                skipping = False
            continue
        out.append(line)
    if skipping:
        raise ValueError("unterminated managed block")
    return "".join(out)
