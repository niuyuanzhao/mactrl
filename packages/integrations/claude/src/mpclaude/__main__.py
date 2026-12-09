"""python -m mpclaude: the claude-select command-line entry point."""

from __future__ import annotations

import sys
from collections.abc import Sequence

from .select_cli import main as _select_main


def main(argv: Sequence[str] | None = None) -> int:
    """Run claude-select with the legacy flag grammar and return its exit code."""
    return _select_main(list(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    raise SystemExit(main())
