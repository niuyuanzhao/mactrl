"""Container data root layout and directory preparation."""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any


def data_root_bind_sources(model: Mapping[str, Any], data_root: Path) -> list[str]:
    """Data-root-relative bind sources of a resolved Compose model, in first-seen order."""
    root = Path(os.path.abspath(data_root))
    found: list[str] = []
    services = model.get("services")
    if not isinstance(services, Mapping):
        raise ValueError("Resolved Compose model has no services mapping.")
    for service in services.values():
        for volume in (service or {}).get("volumes") or ():
            if not isinstance(volume, Mapping) or volume.get("type") != "bind":
                continue
            source = volume.get("source")
            if not isinstance(source, str):
                continue
            try:
                relative = Path(os.path.abspath(source)).relative_to(root)
            except ValueError:
                continue
            text = relative.as_posix()
            if text not in ("", ".") and text not in found:
                found.append(text)
    return found


def prepare_data_dirs(data_root: Path, relative_dirs: Iterable[str], *, dry_run: bool = False) -> list[str]:
    """Create the data root, its lock directory and each declared directory (private mode); return new ones."""
    created = []
    for path in (data_root, data_root / ".locks", *(data_root / rel for rel in relative_dirs)):
        if path.is_dir():
            continue
        if path.exists() or path.is_symlink():
            raise FileExistsError(f"{path} exists and is not a directory.")
        created.append(str(path))
        if not dry_run:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return created
