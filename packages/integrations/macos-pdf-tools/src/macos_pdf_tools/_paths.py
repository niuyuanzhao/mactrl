"""Import-root helpers for standalone macos-pdf-tools scripts (version-agnostic paths only)."""

from __future__ import annotations

from pathlib import Path

import mpcore
from mpcore.paths import in_versioned_interpreter, stable_path


def _standalone_import_roots_for(module_file: str | Path = __file__) -> list[str]:
    """Parent directories of `macos_pdf_tools` and `mpcore` (stable opt paths; skips versioned uv site-packages)."""
    roots: list[str] = []
    for path in (Path(module_file).resolve().parent.parent, Path(mpcore.__file__).resolve().parent.parent):
        if in_versioned_interpreter(path):
            continue
        root = str(stable_path(path))
        if root not in roots:
            roots.append(root)
    return roots
