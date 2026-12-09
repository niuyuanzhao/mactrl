"""Shared stable Python/Cellar path helpers for standalone macos-pdf-tools scripts."""

from __future__ import annotations

from pathlib import Path
import re

import mpcore

_UV_PYTHON_EXE_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")


def _uv_python_prefix_index(parts: tuple[str, ...]) -> int | None:
    """Index of `.local` in `.../.local/share/uv/python/...`, or None."""
    marker = (".local", "share", "uv", "python")
    for index in range(len(parts) - len(marker) + 1):
        if parts[index:index + len(marker)] == marker:
            return index
    return None


def _is_uv_python_site_packages(path: Path) -> bool:
    """True when `path` is a versioned uv-managed CPython site-packages directory."""
    index = _uv_python_prefix_index(path.parts)
    return index is not None and "site-packages" in path.parts[index + 4:]


def _stable_path(path: Path) -> Path:
    parts = path.parts
    if "Cellar" in parts:
        index = parts.index("Cellar")
        if len(parts) > index + 3:
            candidate = Path(*parts[:index], "opt", parts[index + 1], *parts[index + 3:])
            if candidate.exists():
                return candidate
    uv_index = _uv_python_prefix_index(parts)
    if (
        uv_index is not None
        and len(parts) == uv_index + 7
        and parts[uv_index + 5] == "bin"
        and _UV_PYTHON_EXE_RE.fullmatch(parts[uv_index + 6])
    ):
        candidate = Path(*parts[:uv_index], ".local", "bin", "python3")
        if candidate.exists() or candidate.is_symlink():
            return candidate
    return path


def _standalone_import_roots_for(module_file: str | Path = __file__) -> list[str]:
    """Parent directories of `macos_pdf_tools` and `mpcore` (stable opt paths; skips versioned uv site-packages)."""
    roots: list[str] = []
    for path in (Path(module_file).resolve().parent.parent, Path(mpcore.__file__).resolve().parent.parent):
        if _is_uv_python_site_packages(path):
            continue
        root = str(_stable_path(path))
        if root not in roots:
            roots.append(root)
    return roots
