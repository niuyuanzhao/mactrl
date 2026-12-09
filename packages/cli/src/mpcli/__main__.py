"""Runnable `python -m mpcli` entrypoint delegating to the Typer CLI app."""

from __future__ import annotations

from collections.abc import Sequence

from .main import app


def main(argv: Sequence[str] | None = None) -> None:
    """Invoke the mactrl Typer CLI application."""
    if argv is None:
        app(prog_name="mactrl")
    else:
        app(args=list(argv), prog_name="mactrl")


if __name__ == "__main__":
    main()
