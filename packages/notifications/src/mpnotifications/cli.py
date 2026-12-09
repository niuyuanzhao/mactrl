"""Operator CLI for Web Push VAPID key generation."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
from pathlib import Path

from mpnotifications.webpush import generate_vapid_key_file


def build_parser() -> argparse.ArgumentParser:
    """Return the ``python -m mpnotifications.cli`` argument parser."""
    parser = argparse.ArgumentParser(prog="mpnotifications", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    gen = commands.add_parser("generate-vapid-key", help="Create a new VAPID key; refuses to overwrite.")
    gen.add_argument("--out", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run one operator command and print a JSON result line."""
    args = build_parser().parse_args(argv)
    result = {"public_key": generate_vapid_key_file(args.out), "path": str(args.out)}
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
