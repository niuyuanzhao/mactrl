"""Custom build_py hook bundling ``platform/packages/web/`` into ``mpworkspace/web/`` in wheels."""

from __future__ import annotations

import os
from pathlib import Path
import shutil

from setuptools import setup
from setuptools.command.build_py import build_py as _build_py

_EXCLUDED_DIR_NAMES = frozenset({"tests", "node_modules", "__pycache__", ".pytest_cache"})
_EXCLUDED_FILE_NAMES = frozenset({".DS_Store"})
_EXCLUDED_SUFFIXES = frozenset({".pyc", ".pyo"})


def _copy_web_assets(source_web: Path, dest_web: Path) -> None:
    if not (source_web / "index.html").is_file():
        return
    if dest_web.exists():
        shutil.rmtree(dest_web)
    for root, dirs, files in os.walk(source_web):
        dirs[:] = sorted(d for d in dirs if d not in _EXCLUDED_DIR_NAMES)
        rel_root = Path(root).relative_to(source_web)
        target_dir = dest_web / rel_root
        target_dir.mkdir(parents=True, exist_ok=True)
        for fname in sorted(files):
            if fname in _EXCLUDED_FILE_NAMES or Path(fname).suffix in _EXCLUDED_SUFFIXES:
                continue
            shutil.copy2(Path(root) / fname, target_dir / fname)


class build_py(_build_py):  # noqa: N801 - setuptools command class name
    """Copy sibling ``../web`` UI assets into ``<build_lib>/mpworkspace/web`` during wheel builds."""

    def run(self) -> None:
        super().run()
        pkg_root = Path(__file__).resolve().parent
        source_web = pkg_root.parent / "web"
        if source_web.is_dir():
            dest_web = Path(self.build_lib) / "mpworkspace" / "web"
            _copy_web_assets(source_web, dest_web)


setup(cmdclass={"build_py": build_py})
