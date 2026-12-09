"""Numbered Colab slots. `connect` allocates and authorizes the next free slot.

No MCP registration per account. Ordinary list/validate never authenticate.
Both check each ADC slot locally (ADC file plus matching identity receipt; no
network). `validate` adds per-slot `verified`/`error` and exits 1 when any ADC
slot fails; Keychain (oauth2) slots are not checked (`verified: null`).
"""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
import sys

from . import connect as onboarding
from . import profiles
from .plan import cli_plan, discover_ssh_identity
from .slots import AccountError, Registry, default_registry_path, load_registry, save_registry


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser for the slot manager CLI."""
    parser = argparse.ArgumentParser(prog="colab-account", description=__doc__)
    parser.add_argument("--registry", type=Path, default=None)
    meta = parser.add_mutually_exclusive_group()
    meta.add_argument("--claude-fragment", action="store_true",
                      help="Print the declarative Claude Code settings fragment JSON and exit")
    meta.add_argument("--wrapper-manifest", action="store_true",
                      help="Print the standalone wrapper plugin manifest JSON and exit")
    parser.add_argument("--check", action="store_true",
                        help="Alias for `colab-account sync --check` when no subcommand is given")
    sub = parser.add_subparsers(dest="command", required=False)

    sync_cmd = sub.add_parser("sync", help="Reconcile Colab MCP registration, Claude allow permission, and registry")
    sync_cmd.add_argument("--check", action="store_true", help="Read-only check (exit 1 if changes needed)")
    sync_cmd.add_argument("--dry-run", action="store_true", help="Report planned changes without writing")
    sync_cmd.add_argument("--json", action="store_true", help="Emit machine-readable phase result JSON")
    sync_cmd.add_argument("--no-mcp", action="store_true", help="Skip reconciling the user-scope colab MCP entry")
    sync_cmd.add_argument("--uninstall", action="store_true", help="Remove Colab owned MCP entry and permission")
    sync_cmd.add_argument("--settings", help="Override ~/.claude/settings.json path")
    sync_cmd.add_argument("--mcp-command", help="Override colab-cli-mcp command string")

    sub.add_parser("list", aliases=["accounts"])
    sub.add_parser("validate")
    connect = sub.add_parser("connect", help="Automatically connect the next numbered Google account slot")
    connect.add_argument("--colab-cli", type=Path, help="Official colab CLI path (default: COLAB_CLI, then PATH)")
    ssh_config = sub.add_parser("configure-ssh",
                                help="Bind an existing local SSH identity to a slot; never copies key material")
    ssh_config.add_argument("--slot", type=int, required=True)
    ssh_config.add_argument("--identity", type=Path)
    create = sub.add_parser("create-runtime", help="Create a Colab runtime in an explicit slot")
    create.add_argument("--slot", type=int, required=True)
    create.add_argument("--session")
    create.add_argument("--gpu")
    create.add_argument("--tpu")
    create.add_argument("--high-mem", action="store_true")
    for name in ("import-adc", "auth"):
        command = sub.add_parser(name)
        command.add_argument("--slot", type=int, required=True)
        command.add_argument("--expected-email")
        if name == "import-adc":
            command.add_argument("--adc", type=Path, required=True)
    return parser


def _run_sync(ns: argparse.Namespace, registry_path: Path) -> int:
    from .phases import check_registry, resolve_mcp_command, sync_claude_settings, sync_mcp_entry

    check = bool(getattr(ns, "check", False) or getattr(ns, "dry_run", False))
    uninstall = bool(getattr(ns, "uninstall", False))
    no_mcp = bool(getattr(ns, "no_mcp", False))
    emit_json = bool(getattr(ns, "json", False))
    actions: list[str] = []
    warnings: list[str] = []
    errors: list[str] = []
    changed = False

    if not uninstall:
        reg_status, reg_msg = check_registry(registry_path)
        if reg_status == "invalid":
            errors.append(reg_msg)
        elif reg_status == "absent":
            warnings.append(f"{reg_msg}; run `colab-account connect` to enroll a Google Colab slot.")

    if not errors and not no_mcp:
        mcp_cmd = getattr(ns, "mcp_command", None) or resolve_mcp_command()
        mcp_status, mcp_msgs = sync_mcp_entry(check=check, uninstall=uninstall, command=mcp_cmd)
        if mcp_status == "failed":
            errors.extend(mcp_msgs)
        else:
            changed = changed or mcp_status == "changed"
            actions.extend(mcp_msgs)

    if not errors:
        settings_override = getattr(ns, "settings", None)
        settings_path = Path(settings_override).expanduser() if settings_override else None
        st_status, st_msgs = sync_claude_settings(settings_path=settings_path, check=check, uninstall=uninstall)
        if st_status == "failed":
            errors.extend(st_msgs)
        else:
            changed = changed or st_status == "changed"
            actions.extend(st_msgs)

    status = "failed" if errors else ("changed" if changed else "ok")
    payload = {
        "status": status,
        "message": "; ".join(errors) if errors else "",
        "actions": actions,
        "warnings": warnings,
    }
    if emit_json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        for line in actions:
            print(line)
        for line in warnings:
            print(line, file=sys.stderr)
        for line in errors:
            print(f"colab: {line}", file=sys.stderr)
    if errors:
        return 1
    if getattr(ns, "check", False) and not getattr(ns, "dry_run", False) and changed:
        return 1
    return 0


def _create_runtime(ns: argparse.Namespace) -> int:
    account = load_registry(ns.registry).resolve_slot(ns.slot)
    if ns.gpu and ns.tpu:
        raise AccountError("choose either GPU or TPU")
    command = ["new"]
    if ns.session:
        command += ["-s", ns.session]
    if ns.gpu:
        command += ["--gpu", ns.gpu]
    if ns.tpu:
        command += ["--tpu", ns.tpu]
    if ns.high_mem:
        command += ["--high-mem"]
    argv, env = cli_plan(account, command, {**os.environ, "COLAB_ACCOUNTS_FILE": str(ns.registry)})
    os.execve(argv[0], argv, env)
    return 0


def _configure_ssh(ns: argparse.Namespace) -> int:
    registry = load_registry(ns.registry)
    account = registry.resolve_slot(ns.slot)
    identity = ns.identity or discover_ssh_identity(Path.home())
    if identity is None:
        raise AccountError("no host SSH identity found")
    identity = identity.absolute()
    if not identity.is_file() or identity.suffix == ".pub":
        raise AccountError("SSH identity must be an existing private-key path")
    updated = replace(account, ssh_identity=identity)
    accounts = tuple(updated if a.slot == account.slot else a for a in registry.accounts)
    save_registry(ns.registry, Registry(accounts, registry.default_account, registry.legacy_account))
    print(json.dumps({"slot": account.slot, "ssh_identity_bound": True}))
    return 0


def _list(ns: argparse.Namespace, registry: Registry) -> int:
    default = registry.resolve(registry.default_account).slot if registry.default_account else None
    rows, bad = [], False
    for account in registry.accounts:
        verified, reason = profiles.profile_check(account)
        # Keychain (oauth2) slots are listed as connected without a check.
        row = {"slot": account.slot, "auth": account.auth, "connected": verified is not False}
        if ns.command == "validate":
            row["verified"] = verified
            if reason:
                row["error"] = reason
            bad = bad or verified is False
        rows.append(row)
    print(json.dumps({"slots": rows, "default_slot": default}))
    return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] == ["uninstall"]:
        raw = ["sync", "--uninstall", *raw[1:]]
    parser = build_parser()
    ns = parser.parse_args(raw)
    if ns.registry is None:
        ns.registry = default_registry_path()
    if ns.claude_fragment:
        from .manifest import claude_settings_fragment
        print(json.dumps(claude_settings_fragment(), ensure_ascii=False, indent=2))
        return 0
    if ns.wrapper_manifest:
        from .manifest import wrapper_manifest
        print(json.dumps(wrapper_manifest(), ensure_ascii=False, indent=2))
        return 0
    if not ns.command:
        if ns.check:
            ns = parser.parse_args(["sync", "--check"])
            if ns.registry is None:
                ns.registry = default_registry_path()
        else:
            parser.error("a subcommand is required (or pass --claude-fragment / --wrapper-manifest / --check)")
    if ns.command == "sync":
        return _run_sync(ns, ns.registry)
    if ns.command == "connect":
        onboarding.connect(ns.registry, colab_cli=onboarding.resolve_colab_cli(ns.colab_cli))
        return 0
    if ns.command == "create-runtime":
        return _create_runtime(ns)
    if ns.command == "configure-ssh":
        return _configure_ssh(ns)
    registry = load_registry(ns.registry)
    if ns.command in {"list", "accounts", "validate"}:
        return _list(ns, registry)
    account = registry.resolve_slot(ns.slot)
    if account.auth != "adc":
        raise AccountError("the existing Keychain slot is not re-authorized here")
    if ns.command == "import-adc":
        profiles.import_verified_adc(account, ns.adc, ns.expected_email,
                                     identity_transport=onboarding.google_identity)
    else:
        onboarding.authorize_to_profile(account, ns.expected_email)
    print(json.dumps({"slot": account.slot, "authorization": "verified"}))
    return 0


def run(argv: list[str] | None = None) -> int:
    """Run main with the legacy `colab slots:` error contract (exit 2, no credential text)."""
    try:
        return main(argv)
    except AccountError as exc:
        print(f"colab slots: {exc}", file=sys.stderr)
        return 2
    except Exception:
        print("colab slots: operation failed; no credentials printed", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(run())
