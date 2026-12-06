"""Runnable `python -m mpcli` entrypoint delegating to the Typer CLI app."""

from __future__ import annotations

from collections.abc import Sequence

from .main import app


def main(argv: Sequence[str] | None = None) -> None:
    """Invoke the macctl Typer CLI application."""
    if argv is None:
        app()
    else:
        app(args=list(argv))


if __name__ == "__main__":
    main()
