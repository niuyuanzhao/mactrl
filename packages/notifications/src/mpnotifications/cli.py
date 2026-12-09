"""Operator commands: import legacy Web Push subscriptions and create a VAPID key explicitly."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from collections.abc import Mapping, Sequence
import stat
from typing import Any

from mpcore.credentials import CredentialBroker
from mpcore.fs import write_file_locked
from mpcore.http_guard import ResolverFn
from mpcore.paths import plugin_state_dir, state_dir as core_state_dir
from mpnotifications.router import NotificationRouter, subscription_client_id
from mpnotifications.webpush import generate_vapid_key_file, load_vapid_key

DEFAULT_SCOPE = "workspace-bell"
_MAX_LEGACY_BYTES = 4 * 1024 * 1024
_MAX_VAPID_BYTES = 64 * 1024


def default_legacy_workspace_dir(
    *,
    env: Mapping[str, str] | None = None,
    home: Path | str | None = None,
) -> Path:
    """Return the legacy workspace data directory (``WORKSPACE_CACHE_DIR`` or sibling ``workspace`` state dir)."""
    source = os.environ if env is None else env
    configured = (source.get("WORKSPACE_CACHE_DIR") or "").strip()
    if configured:
        user_home = Path(home) if home is not None else Path((source.get("HOME") or "").strip() or Path.home())
        if configured == "~":
            return user_home
        if configured.startswith("~/"):
            return user_home / configured[2:]
        return Path(configured).expanduser()
    # Derive the legacy sibling directory without duplicating platform path constants.
    return core_state_dir(env={}, home=home).parent / "workspace"


def _read_regular_nofollow(path: Path, *, max_bytes: int, label: str) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{label} must be a regular file.")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > max_bytes:
        raise ValueError(f"{label} exceeds maximum allowed size.")
    return data


def _read_legacy_list(path: Path) -> list[Any]:
    data = _read_regular_nofollow(path, max_bytes=_MAX_LEGACY_BYTES, label="Legacy subscription file")
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ValueError("Legacy subscription file is not valid JSON.") from None
    if not isinstance(parsed, list):
        raise ValueError("Legacy subscription file must contain a JSON list.")
    return parsed


def import_legacy_subscriptions(
    legacy_path: Path | str,
    router: NotificationRouter,
    *,
    scope: str = DEFAULT_SCOPE,
    resolve_dns: bool = False,
) -> dict[str, int]:
    """Import a legacy ``[{endpoint, keys: {p256dh, auth}}]`` list into the router store under ``scope``.

    The source is opened read-only; the store is written once under its lock with an atomic
    replace. Client IDs match what ``/api/push/sub`` derives, so a later re-subscribe from the
    same browser updates the imported row instead of duplicating it. Static URL/egress checks
    run at import time without live DNS so offline/boot startups never hang or drop rows; DNS
    resolution and IP pinning still run at delivery time.
    """
    rows = _read_legacy_list(Path(legacy_path))
    entries: list[tuple[str, str, str, str]] = []
    malformed = 0
    for row in rows:
        keys = row.get("keys") if isinstance(row, dict) else None
        endpoint = row.get("endpoint") if isinstance(row, dict) else None
        if not isinstance(endpoint, str) or not isinstance(keys, dict):
            malformed += 1
            continue
        p256dh, auth = keys.get("p256dh"), keys.get("auth")
        if not isinstance(p256dh, str) or not isinstance(auth, str):
            malformed += 1
            continue
        entries.append((subscription_client_id(endpoint), endpoint, p256dh, auth))
    imported, skipped = (
        router.import_subscriptions(entries, scope=scope, resolve_dns=resolve_dns)
        if entries
        else (0, 0)
    )
    return {"total": len(rows), "imported": imported, "skipped": skipped + malformed}


def migrate_legacy_vapid_key(
    legacy_path: Path | str,
    target_path: Path | str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Copy a validated legacy P-256 ``vapid.pem`` to ``target_path`` with mode 0600 without overwriting.

    Rotating or overwriting an existing VAPID key invalidates every installed browser subscription,
    so existing targets are preserved untouched and the legacy file is opened read-only with ``O_NOFOLLOW``.
    """
    src = Path(legacy_path)
    dst = Path(target_path)
    if dst.exists() or dst.is_symlink():
        return {"status": "exists", "source": str(src), "target": str(dst)}
    if not src.exists() or src.is_symlink():
        return {"status": "missing", "source": str(src), "target": str(dst)}
    try:
        if src.resolve() == dst.resolve():
            return {"status": "same_path", "source": str(src), "target": str(dst)}
    except OSError:
        pass
    raw = _read_regular_nofollow(src, max_bytes=_MAX_VAPID_BYTES, label="Legacy VAPID key")
    parsed = load_vapid_key(raw)
    if dry_run:
        return {"status": "would_copy", "source": str(src), "target": str(dst), "public_key": parsed.public_key_b64}
    try:
        write_file_locked(dst, raw, mode="create_exclusive", file_mode=0o600)
    except FileExistsError:
        return {"status": "exists", "source": str(src), "target": str(dst)}
    return {"status": "copied", "source": str(src), "target": str(dst), "public_key": parsed.public_key_b64}


def migrate_legacy_notifications(
    legacy_dir: Path | str | None = None,
    target_state_dir: Path | str | None = None,
    *,
    vapid_target: Path | str | None = None,
    subs_target: Path | str | None = None,
    scope: str = DEFAULT_SCOPE,
    resolver: ResolverFn | None = None,
    auto_generate_vapid: bool = False,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
    home: Path | str | None = None,
) -> dict[str, Any]:
    """Migrate legacy ``vapid.pem`` and ``push-subs.json`` non-destructively into the new workspace state dir.

    When ``auto_generate_vapid`` is True and neither the target nor legacy ``vapid.pem`` exists
    (true greenfield install), generates a new 0600 P-256 key at ``vapid_target``.
    """
    src_dir = Path(legacy_dir) if legacy_dir is not None else default_legacy_workspace_dir(env=env, home=home)
    dst_dir = Path(target_state_dir) if target_state_dir is not None else plugin_state_dir("workspace", env=env, home=home)
    vapid_dst = Path(vapid_target) if vapid_target is not None else dst_dir / "vapid.pem"
    subs_dst = Path(subs_target) if subs_target is not None else dst_dir / "push-subscriptions.json"

    vapid_result = migrate_legacy_vapid_key(src_dir / "vapid.pem", vapid_dst, dry_run=dry_run)
    if vapid_result["status"] == "missing" and auto_generate_vapid:
        if dry_run:
            vapid_result = {"status": "would_generate", "target": str(vapid_dst)}
        else:
            try:
                pub = generate_vapid_key_file(vapid_dst)
                vapid_result = {"status": "generated", "target": str(vapid_dst), "public_key": pub}
            except FileExistsError:
                vapid_result = {"status": "exists", "target": str(vapid_dst)}

    legacy_subs = src_dir / "push-subs.json"
    if subs_dst.exists() or subs_dst.is_symlink():
        subs_result: dict[str, Any] = {"status": "exists", "source": str(legacy_subs), "target": str(subs_dst)}
    elif not legacy_subs.is_file() or legacy_subs.is_symlink():
        subs_result = {"status": "missing", "source": str(legacy_subs), "target": str(subs_dst)}
    elif dry_run:
        rows = _read_legacy_list(legacy_subs)
        subs_result = {"status": "would_import", "source": str(legacy_subs), "target": str(subs_dst), "total": len(rows)}
    else:
        router = NotificationRouter(subs_dst, CredentialBroker(), resolver=resolver)
        counts = import_legacy_subscriptions(legacy_subs, router, scope=scope)
        subs_result = {"status": "imported", "source": str(legacy_subs), "target": str(subs_dst), **counts}

    return {"vapid": vapid_result, "subscriptions": subs_result, "dry_run": dry_run}


def build_parser() -> argparse.ArgumentParser:
    """Return the ``python -m mpnotifications.cli`` argument parser."""
    parser = argparse.ArgumentParser(prog="mpnotifications", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    imp = commands.add_parser("import-legacy-subscriptions", help="Copy legacy push subscriptions into the store.")
    imp.add_argument("--legacy", type=Path, required=True, help="Legacy push-subs.json (read-only).")
    imp.add_argument("--store", type=Path, required=True, help="Target push-subscriptions.json (0600, atomic).")
    imp.add_argument("--scope", default=DEFAULT_SCOPE)
    gen = commands.add_parser("generate-vapid-key", help="Create a new VAPID key; refuses to overwrite.")
    gen.add_argument("--out", type=Path, required=True)
    mig = commands.add_parser("migrate-legacy", help="Non-destructively migrate legacy vapid.pem and push-subs.json.")
    mig.add_argument("--legacy-dir", type=Path, default=None, help="Legacy workspace state directory.")
    mig.add_argument("--state-dir", type=Path, default=None, help="Target workspace state directory.")
    mig.add_argument("--vapid-out", type=Path, default=None, help="Target vapid.pem path.")
    mig.add_argument("--store", type=Path, default=None, help="Target push-subscriptions.json path.")
    mig.add_argument("--scope", default=DEFAULT_SCOPE)
    mig.add_argument("--generate-if-missing", action="store_true", help="Generate a new VAPID key on greenfield installs.")
    mig.add_argument("--dry-run", action="store_true", help="Report planned actions without writing.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run one operator command and print a JSON result line."""
    args = build_parser().parse_args(argv)
    if args.command == "import-legacy-subscriptions":
        result: dict[str, Any] = import_legacy_subscriptions(
            args.legacy, NotificationRouter(args.store, CredentialBroker()), scope=args.scope,
        )
    elif args.command == "migrate-legacy":
        result = migrate_legacy_notifications(
            args.legacy_dir,
            args.state_dir,
            vapid_target=args.vapid_out,
            subs_target=args.store,
            scope=args.scope,
            auto_generate_vapid=args.generate_if_missing,
            dry_run=args.dry_run,
        )
    else:
        result = {"public_key": generate_vapid_key_file(args.out), "path": str(args.out)}
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
