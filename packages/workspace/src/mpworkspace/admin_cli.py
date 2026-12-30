"""Administrative subcommands: ``passwd`` (set the login password) and ``serve-map``."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
import getpass
from pathlib import Path
import sys

from mpworkspace.auth import encode_password_record, write_password_file
from mpworkspace.proxy.settings import all_subport_specs
from mpworkspace.serve_map import DEFAULT_SERVE_OFFSET, apply_serve_map, compute_serve_map, resolve_tailscale_bin
from mpworkspace.web_apps import WebAppsRegistry, resolve_web_apps_path

ADMIN_COMMANDS = frozenset({"passwd", "serve-map"})


def _read_new_password(prompt: Callable[[str], str], stdin_line: str | None) -> str:
    if stdin_line is not None:
        password = stdin_line.rstrip("\r\n")
        if not password:
            raise ValueError("Empty password on stdin.")
        return password
    first = prompt("New workspace password: ")
    if not first:
        raise ValueError("Empty password.")
    if prompt("Repeat password: ") != first:
        raise ValueError("Passwords do not match.")
    return first


def run_passwd(argv: Sequence[str], *, prompt: Callable[[str], str] = getpass.getpass) -> int:
    """Set or reset the password record file (0600); the password never touches argv or logs."""
    parser = argparse.ArgumentParser(prog="python -m mpworkspace passwd", description=run_passwd.__doc__)
    parser.add_argument("--password-file", type=Path, required=True, help="Password record file to write.")
    parser.add_argument("--password-stdin", action="store_true", help="Read one password line from stdin.")
    args = parser.parse_args(argv)
    try:
        password = _read_new_password(prompt, sys.stdin.readline() if args.password_stdin else None)
        write_password_file(args.password_file.expanduser(), encode_password_record(password))
    except (ValueError, OSError) as exc:
        sys.stderr.write(f"passwd: {exc}\n")
        return 1
    sys.stdout.write(f"Password record written to {args.password_file}\n")
    return 0


def run_serve_map(argv: Sequence[str]) -> int:
    """Print (default) or apply the tailscale-serve HTTPS map for the main port and proxies."""
    parser = argparse.ArgumentParser(prog="python -m mpworkspace serve-map", description=run_serve_map.__doc__)
    parser.add_argument("--port", type=int, required=True, help="Workspace main port (for example 8850).")
    parser.add_argument("--serve-offset", type=int, default=DEFAULT_SERVE_OFFSET)
    parser.add_argument("--no-proxies", action="store_true", help="Map only the main workspace port.")
    parser.add_argument("--bundle-settings", type=Path, default=None, help="Bundle settings file.")
    parser.add_argument("--web-apps-file", type=Path, default=None,
                        help="WebApp declarations (default: web-apps.yaml next to --bundle-settings).")
    parser.add_argument("--apply", action="store_true", help="Run tailscale serve for every mapping.")
    parser.add_argument("--tailscale-bin", default=None, help="Path to the tailscale CLI.")
    args = parser.parse_args(argv)
    try:
        path = resolve_web_apps_path(args.web_apps_file, args.bundle_settings)
        registry = WebAppsRegistry(path, base_port=args.port, serve_offset=args.serve_offset)
        extra = () if args.no_proxies else registry.to_subport_specs(args.port)
        if args.apply and extra:
            raise ValueError("Declarative WebApp listeners are not active; print the map without --apply.")
        proxies = () if args.no_proxies else all_subport_specs(extra)
        mappings = compute_serve_map(args.port, proxies, serve_offset=args.serve_offset)
    except ValueError as exc:
        sys.stderr.write(f"serve-map: {exc}\n")
        return 2
    for mapping in mappings:
        sys.stdout.write(f"{mapping.name}\thttps:{mapping.public_port}\t-> http://127.0.0.1:{mapping.local_port}\n")
    if not args.apply:
        return 0
    tailscale = resolve_tailscale_bin(args.tailscale_bin)
    if tailscale is None:
        sys.stderr.write("serve-map: tailscale CLI not found\n")
        return 1
    failed = 0
    for mapping, ok, detail in apply_serve_map(mappings, tailscale):
        if not ok:
            failed += 1
            sys.stderr.write(f"serve-map: {mapping.name} failed: {detail}\n")
    sys.stdout.write(f"applied {len(mappings) - failed}/{len(mappings)} mappings\n")
    return 0 if failed == 0 else 1


def run_admin(argv: Sequence[str]) -> int:
    """Dispatch ``passwd`` or ``serve-map`` (argv[0] names the subcommand)."""
    command, rest = argv[0], list(argv[1:])
    if command == "passwd":
        return run_passwd(rest)
    return run_serve_map(rest)
