"""Colab runtime keepalive job and LaunchAgent manager (`colab-keepalive`).

Subcommands:
  run       perform one keepalive round for every registry account (scheduled every 240 s)
  status    print each slot's state without executing anything (or check agent with --json/--check)
  sync      reconcile the colab-keepalive LaunchAgent cleanly (skips when no registry exists)
  install   install/update the colab-keepalive LaunchAgent
  uninstall boot out and remove the colab-keepalive LaunchAgent
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import json
import os
from pathlib import Path
import sys
from typing import Any

from .keepalive import RoundSettings, legacy_root, run_account, status_account
from .slots import AccountError, default_registry_path, load_registry

USAGE = "usage: colab-keepalive [run|status|sync|install|uninstall]"


def settings_from_env(env: Mapping[str, str] | None = None) -> RoundSettings:
    """Read COLAB_KEEPALIVE_WAIT (seconds, default 40) and COLAB_KEEPALIVE_IDLE_ROUNDS (default 3)."""
    env = os.environ if env is None else env
    defaults = RoundSettings()
    return RoundSettings(wait=float(env.get("COLAB_KEEPALIVE_WAIT") or defaults.wait),
                         idle_rounds=int(env.get("COLAB_KEEPALIVE_IDLE_ROUNDS") or defaults.idle_rounds))


def _resolve_profile(profile_arg: str | None, plist_dir: Path | None) -> Any:
    from .phases import default_keepalive_profile, load_profile_from_yaml

    loaded = load_profile_from_yaml(profile_arg)
    if loaded is not None:
        from .manifest import KEEPALIVE_SERVICE_SUFFIX
        if any(getattr(s, "label", "").endswith(KEEPALIVE_SERVICE_SUFFIX) for s in getattr(loaded, "services", ()) or ()):
            return loaded
    return default_keepalive_profile(plist_dir=plist_dir)


def _run_agent_cmd(
    action: str,
    *,
    profile_arg: str | None = None,
    plist_dir: Path | None = None,
    dry_run: bool = False,
    check: bool = False,
    emit_json: bool = False,
    runner: Any = None,
) -> int:
    from .phases import install_keepalive_service, uninstall_keepalive_service

    readonly = dry_run or check
    if action == "sync" and not default_registry_path().exists():
        msg = f"no Colab account registry ({default_registry_path()}); keepalive agent is not needed"
        if emit_json:
            print(json.dumps({"status": "skipped", "message": msg, "actions": [], "warnings": []}, ensure_ascii=False))
        else:
            print(msg)
        return 0

    profile = _resolve_profile(profile_arg, plist_dir)
    if action == "uninstall":
        if readonly:
            from .manifest import KEEPALIVE_DEFAULT_LABEL
            target = plist_dir or (Path.home() / "Library" / "LaunchAgents")
            exists = (target / f"{KEEPALIVE_DEFAULT_LABEL}.plist").is_file()
            status = "changed" if exists else "ok"
            message = f"{KEEPALIVE_DEFAULT_LABEL} would be removed" if exists else f"{KEEPALIVE_DEFAULT_LABEL} is not installed"
        else:
            status, message = uninstall_keepalive_service(profile, runner=runner, plist_dir=plist_dir)
    else:
        try:
            status, message = install_keepalive_service(profile, check=readonly, runner=runner, plist_dir=plist_dir)
        except LookupError as exc:
            status, message = "failed", str(exc)

    if emit_json:
        print(json.dumps({
            "status": status,
            "message": "" if status == "ok" else message,
            "actions": [message] if status == "changed" else [],
            "warnings": [],
        }, ensure_ascii=False))
    else:
        print(message, file=sys.stderr if status in ("failed", "missing") else sys.stdout)

    if status == "failed":
        return 1
    if status == "missing":
        return 2
    if check and not dry_run and status == "changed":
        return 1
    return 0


class _UsageParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        del message
        print(USAGE, file=sys.stderr)
        raise SystemExit(2)


def _build_parser() -> argparse.ArgumentParser:
    parser = _UsageParser(prog="colab-keepalive", description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="Alias for `colab-keepalive sync --check`")
    sub = parser.add_subparsers(dest="command", required=False)
    sub.add_parser("run", help="Perform one keepalive round for every registry account")

    st = sub.add_parser("status", help="Show keepalive status per slot (or LaunchAgent status with --check/--json)")
    st.add_argument("--profile", default=None)
    st.add_argument("--plist-dir", type=Path, default=None)
    st.add_argument("--check", action="store_true")
    st.add_argument("--dry-run", action="store_true")
    st.add_argument("--json", action="store_true")

    for name in ("sync", "install", "uninstall"):
        cmd = sub.add_parser(name, help=f"{name.capitalize()} the colab-keepalive LaunchAgent")
        cmd.add_argument("--profile", default=None)
        cmd.add_argument("--plist-dir", type=Path, default=None)
        cmd.add_argument("--dry-run", action="store_true")
        cmd.add_argument("--check", action="store_true")
        cmd.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None, *, runner: Any = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw:
        command = "run"
        ns = argparse.Namespace(command="run", profile=None, plist_dir=None, dry_run=False, check=False, json=False)
    else:
        parser = _build_parser()
        try:
            ns = parser.parse_args(raw)
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else 2
        if not ns.command:
            if ns.check:
                ns = parser.parse_args(["sync", "--check"])
            else:
                print(USAGE, file=sys.stderr)
                return 2
        command = ns.command

    if command in ("sync", "install", "uninstall"):
        return _run_agent_cmd(
            command,
            profile_arg=ns.profile,
            plist_dir=ns.plist_dir,
            dry_run=ns.dry_run,
            check=ns.check,
            emit_json=ns.json,
            runner=runner,
        )

    if command == "status" and (ns.check or ns.dry_run or ns.json or ns.profile or ns.plist_dir):
        return _run_agent_cmd(
            "sync",
            profile_arg=ns.profile,
            plist_dir=ns.plist_dir,
            dry_run=ns.dry_run,
            check=ns.check or True,
            emit_json=ns.json,
            runner=runner,
        )

    try:
        settings = settings_from_env()
    except ValueError:
        print("invalid COLAB_KEEPALIVE_WAIT or COLAB_KEEPALIVE_IDLE_ROUNDS", file=sys.stderr)
        return 2
    try:
        registry = load_registry()
        accounts = tuple(registry.accounts)
        # Never write to state/probe directories shared by two accounts.
        roots = [a.keepalive_dir.resolve() for a in accounts]
        if not accounts or len(set(roots)) != len(roots):
            raise AccountError("account state directories overlap")
        old_root = legacy_root().resolve()
        if any(root == old_root for root in roots):
            raise AccountError("account state directory must differ from legacy state directory")
        if registry.legacy_account is not None:
            registry.resolve(registry.legacy_account)
    except AccountError:
        print("unconfigured: Colab account registry missing or invalid; no probes started.", file=sys.stderr)
        return 2
    status_mode = command == "status"
    result = 0
    for account in accounts:
        legacy_dir = old_root if account.account_id == registry.legacy_account else None
        try:
            rc = (status_account(account, legacy_dir=legacy_dir) if status_mode
                  else run_account(account, legacy_dir=legacy_dir, settings=settings))
            result = max(result, rc)
        except (OSError, AccountError):
            # Exception text may carry credentials or URLs; never retry with another account.
            print("slot %s: keepalive unavailable" % account.slot, file=sys.stderr)
            result = 1
    return result


if __name__ == "__main__":
    raise SystemExit(main())
