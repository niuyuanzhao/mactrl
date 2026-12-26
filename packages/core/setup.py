"""Custom build_py hook shipping the site-level UCP egress proxy cleanup ``.pth`` file.

The ``.pth`` line performs a single ``os.environ.get`` check on interpreter startup; when
``MACTRL_UCP_EGRESS_PROXY`` is absent (the normal case) it imports nothing. When a managed-Python
stdio MCP server or hook is spawned as a child of Claude Code under UCP egress filtering, the hook
strips only the sentinel-matching proxy variables before application code imports HTTP clients.
"""

from __future__ import annotations

from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py as _build_py

PTH_FILENAME = "mactrl_egress_cleanup.pth"
PTH_CONTENT = (
    'import os; os.environ.get("MACTRL_UCP_EGRESS_PROXY") and '
    '__import__("mpcore.egress_proxy", fromlist=("strip_egress_proxy_env",)).strip_egress_proxy_env()\n'
)


class build_py(_build_py):  # noqa: N801 - setuptools command class name
    """Write ``mactrl_egress_cleanup.pth`` to wheel purelib root during builds."""

    def run(self) -> None:
        super().run()
        pth_path = Path(self.build_lib) / PTH_FILENAME
        pth_path.parent.mkdir(parents=True, exist_ok=True)
        pth_path.write_text(PTH_CONTENT, encoding="utf-8")


setup(cmdclass={"build_py": build_py})
