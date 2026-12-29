"""`mpclaude-cpa-overrides`: render CPA upstream overrides and credential policy into CPA's files.

Usage: ``mpclaude-cpa-overrides [--check | status | --agent]``

* default: declaration + account directory -> our groups in the CPA config; silent when unchanged;
* ``--check``: report whether a rewrite is due, write nothing;
* ``status``: print each override's state (no tokens or e-mail addresses);
* ``--agent``: LaunchAgent mode, prints one timestamped line only when the status changed.

Rules: unchanged inputs write no byte (launchd triggers many times a day); the config is written
in place (inode kept), read back and rolled back on mismatch, never backed up (it holds tokens),
and forced to 0600. CPA hot-reloads its config, so it is not restarted. Credential policy is
applied first and independently: an invalid policy is reported but does not block overrides.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx

from mpcore.fs import write_file_locked

from . import cpa_auth_policy as policy_mod
from . import cpa_overrides as overrides
from . import resolve_cpa_settings, state_dir
from .cpa_config import CpaConfigError, apply_log_retention, client_key, write_config

DEFAULT_CONF = "/opt/homebrew/etc/cliproxyapi.conf"
DEFAULT_CPA_BASE = "http://127.0.0.1:8317"


def default_paths(env: Mapping[str, str] | None = None) -> dict[str, Path]:
    """Default file locations; honour ``MPGATEWAY_CPA_SETTINGS``, ``CPA_CONF``, and ``CPA_AUTH_DIR``."""
    source = os.environ if env is None else env
    base = state_dir(source) / "cpa"
    settings = resolve_cpa_settings(env=source)
    return {
        "conf": Path(source.get("CPA_CONF") or (str(settings.cpa_conf) if settings.cpa_conf else DEFAULT_CONF)),
        "auth_dir": Path(
            source.get("CPA_AUTH_DIR")
            or (str(settings.cpa_auth_dir) if settings.cpa_auth_dir else str(Path.home() / ".cli-proxy-api"))
        ),
        "declaration": settings.cpa_declaration or (base / "cpa-upstream-overrides.json"),
        "status": settings.cpa_status or (base / "cpa-upstream-status.json"),
        "policy": settings.cpa_policy or (base / "cpa-auth-policy.json"),
        "management_env": settings.cpa_management_env or (base / "cpa-management.env"),
    }


def observed_models(
    text: str, base: str, *, accept: Callable[[set[str] | None], bool] | None = None, settle_s: float = 0.0,
    transport: httpx.BaseTransport | None = None, sleep: Callable[[float], None] = time.sleep, interval_s: float = 0.5,
) -> tuple[set[str] | None, bool]:
    """Observe CPA ``/v1/models`` with one scoped client/key until ``accept`` passes or deadline expires."""
    key = client_key(text)
    if not key:
        return None, False
    url, deadline = base.rstrip("/") + "/v1/models", time.monotonic() + max(0.0, settle_s)
    with httpx.Client(transport=transport, timeout=5.0) as client:
        while True:
            try:
                response = client.get(url, headers={"Authorization": "Bearer " + key})
                response.raise_for_status()
                ids: set[str] | None = {
                    item.get("id") for item in response.json().get("data", []) if isinstance(item, dict)
                }
            except (httpx.HTTPError, ValueError):
                ids = None
            if accept is None:
                return ids, ids is not None
            if accept(ids):
                return ids, True
            if settle_s <= 0.0 or time.monotonic() >= deadline:
                return ids, False
            sleep(interval_s)


def cpa_models(text: str, base: str, *, transport: httpx.BaseTransport | None = None) -> set[str] | None:
    """Model ids CPA lists for the config's first client key; None when unknown."""
    return observed_models(text, base, transport=transport)[0]


def _listed(items: Mapping[str, Any], ids: set[str] | None) -> dict[str, bool | None]:
    return {name: (None if ids is None else name in ids) for name in items}


def _settled(items: Mapping[str, Mapping[str, Any]], lists: Mapping[str, bool | None]) -> bool:
    """CPA's list matches what was written: rendered entries listed, unrendered entries absent."""
    return all(lists[name] is not None and lists[name] == bool(items[name]["rendered"]) for name in items)


def _load_status(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _save_status(path: Path, doc: Mapping[str, Any]) -> bool:
    """Write the status file only when its content changed; return whether it was written."""
    text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    if path.is_dir():
        raise overrides.Invalid("status_path_is_a_directory")
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    write_file_locked(path, text.encode("utf-8"), file_mode=0o644)
    return True


_SKIP_TEXT = {"superseded_by_newer_login": "superseded by a newer login of the same account",
              "account_disabled": "account disabled", "token_expired": "token expired", "no_token": "no token"}


def _describe(name: str, state: Mapping[str, Any]) -> str:
    """One human line per override (plan types, expiry and hashed ids only)."""
    head = f"{name} -> {state.get('channel')}:{state.get('upstream_model')}"
    if state.get("state") == "disabled":
        return f"{head}  disabled"
    parts = []
    for row in state.get("accounts") or []:
        raw = row.get("skipped") or "ok"
        tag = ("taken by another override: " + raw.split(":", 1)[1]) if raw.startswith("account_taken_by:") \
            else _SKIP_TEXT.get(raw, raw)
        parts.append(f"{row.get('plan_type')}#{row.get('id')} until {row.get('expires_at')} {tag}")
    cpa = {True: "listed by CPA", False: "not listed by CPA", None: "CPA list unknown"}[state.get("cpa_lists")]
    label = {"active": f"active ({state.get('rendered')} accounts)", "no_usable_account": "no usable account",
             "no_matching_account": "no matching account"}.get(state.get("state"), str(state.get("state")))
    return f"{head}  {label} / {cpa}" + ("\n      " + "\n      ".join(parts) if parts else "")


def run(args: argparse.Namespace, *, out: Callable[[str, bool], None],
        transport: httpx.BaseTransport | None = None, sleep: Callable[[float], None] = time.sleep) -> int:
    agent, readonly = args.agent, bool(args.check or args.mode)
    conf = Path(args.conf)
    if not conf.is_file():
        if not agent:
            out(f"CPA is not installed ({conf} not found); skipping upstream overrides.", False)
        return 0
    status_path = Path(args.status_file)
    previous = _load_status(status_path)
    try:
        policy_summary = policy_mod.apply(
            policy_mod.load_policy(Path(args.policy)), auth_dir=Path(args.auth_dir), base=args.cpa_base,
            key_provider=lambda: policy_mod.management_key(Path(args.management_env)), readonly=readonly,
            transport=transport)
    except policy_mod.Invalid as exc:
        policy_summary = {"providers": {}, "error": f"policy_invalid:{exc}"}
    noisy = policy_summary["error"] or any(b["patched"] or b["failed"] for b in policy_summary["providers"].values())
    if args.check and any(b["pending"] for b in policy_summary["providers"].values()):
        noisy = True
    if noisy and args.mode != "status":
        out(policy_mod.describe(policy_summary), bool(policy_summary["error"]))

    try:
        doc, decl_sha = overrides.load_declaration(Path(args.declaration))
    except overrides.Invalid as exc:
        error = f"declaration_invalid:{exc}"
        if not readonly and previous.get("error") != error:
            _save_status(status_path, {**previous, "error": error})
        out(f"CPA upstream overrides: declaration unreadable ({exc}); CPA config untouched.", True)
        return 1
    accounts, unreadable = overrides.read_accounts(Path(args.auth_dir))
    groups, items = overrides.plan(doc, accounts)
    text = conf.read_text(encoding="utf-8")
    try:
        overrides_text = overrides.apply_v8(text, groups, doc)
    except overrides.Invalid as exc:
        error = str(exc)
        if not readonly and previous.get("error") != error:
            _save_status(status_path, {**previous, "error": error})
        out(f"CPA upstream overrides: {exc}; CPA config untouched.", True)
        return 1
    overrides_changed = overrides_text != text
    new_text = overrides_text
    log_cap = getattr(args, "logs_max_total_size_mb", None)
    log_error: str | None = None
    if log_cap is not None:
        try:
            new_text = apply_log_retention(overrides_text, log_cap)
        except CpaConfigError as exc:
            # The same write carries refreshed tokens, so a log cap problem is only reported.
            log_error = f"log_retention:{exc}"
    logs_changed = new_text != overrides_text
    changed = new_text != text
    if args.check:
        if overrides_changed and logs_changed:
            msg = f"managed groups and log retention (logs-max-total-size-mb={log_cap}) would be rewritten."
        elif overrides_changed:
            msg = "managed groups would be rewritten."
        elif logs_changed:
            msg = f"log retention (logs-max-total-size-mb={log_cap}) would be updated."
        else:
            msg = "already match the declaration."
        out("CPA upstream overrides: " + msg, False)
        if log_error:
            out(f"CPA log retention: not applied ({log_error}).", True)
        return 0
    if changed and not readonly:
        try:
            write_config(conf, text, new_text)
        except (OSError, ValueError, CpaConfigError) as exc:
            out(f"CPA upstream overrides: write failed and was rolled back ({type(exc).__name__}).", True)
            return 1
    elif not readonly and groups and stat.S_IMODE(conf.stat().st_mode) & 0o077:
        os.chmod(conf, 0o600)

    ids, _ = observed_models(
        new_text, args.cpa_base,
        accept=lambda obs: _settled(items, _listed(items, obs)),
        settle_s=args.settle if overrides_changed else 0.0,
        transport=transport, sleep=sleep,
    )
    lists = _listed(items, ids)

    status = overrides.status_doc(items, declaration_sha=decl_sha, accounts=accounts, unreadable=unreadable,
                                  cpa_lists=lists, error=log_error)
    status["config_written_at"] = (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) if changed
                                   else previous.get("config_written_at"))
    status["auth_policy"] = {"error": policy_summary["error"],
                             "pending": {p: b["pending"] - b["patched"]
                                         for p, b in sorted(policy_summary["providers"].items())}}
    if args.mode == "status":
        out("  " + policy_mod.describe(policy_summary), False)
        out(f"declaration sha256 {str(decl_sha)[:12]} / CPA config "
            + ("needs re-rendering" if changed else "matches the declaration"), False)
        if not items:
            out("(no overrides declared)", False)
        for name, state in status["overrides"].items():
            out("  " + _describe(name, state), False)
        plans = ", ".join(f"{ch}: " + " ".join(f"{p}x{n}" for p, n in sorted(v.items()))
                          for ch, v in sorted(status["plan_types"].items()))
        out(f"  plan types in the account directory: {plans or 'none'}"
            + (f" / {unreadable} unreadable files" if unreadable else ""), False)
        return 0
    wrote = _save_status(status_path, status)
    if agent and not wrote:
        return 0
    if overrides_changed:
        live = [name for name, state in items.items() if state["rendered"]]
        out("CPA upstream overrides: re-rendered managed groups (" + (", ".join(live) or "none active") + ").", False)
    if logs_changed:
        out(f"CPA log retention: updated observability.logs.logs-max-total-size-mb to {log_cap}.", False)
    if log_error:
        out(f"CPA log retention: not applied ({log_error}).", True)
    for name, state in status["overrides"].items():
        if state["enabled"] and (state["state"] != "active" or state["cpa_lists"] is False):
            out("CPA upstream overrides: " + _describe(name, state), True)
    return 0


def build_parser(env: Mapping[str, str] | None = None) -> argparse.ArgumentParser:
    source = os.environ if env is None else env
    paths = default_paths(source)
    settings = resolve_cpa_settings(env=source)
    parser = argparse.ArgumentParser(
        prog="mpclaude-cpa-overrides",
        description=__doc__.splitlines()[0],
        allow_abbrev=False,
    )
    parser.add_argument("mode", nargs="?", choices=["status"], help="print the current state only")
    parser.add_argument("--check", action="store_true", help="report only, write nothing")
    parser.add_argument("--agent", action="store_true", help="LaunchAgent mode")
    parser.add_argument("--conf", default=str(paths["conf"]))
    parser.add_argument("--auth-dir", default=str(paths["auth_dir"]))
    parser.add_argument("--declaration", default=str(paths["declaration"]))
    parser.add_argument("--status-file", default=str(paths["status"]))
    parser.add_argument("--policy", default=str(paths["policy"]))
    parser.add_argument("--management-env", default=str(paths["management_env"]))
    parser.add_argument("--cpa-base", default=DEFAULT_CPA_BASE)
    parser.add_argument("--settle", type=float, default=15.0, help="seconds to wait for CPA's hot reload")
    parser.add_argument(
        "--logs-max-total-size-mb",
        type=int,
        default=settings.cpa_logs_max_total_size_mb,
        help="managed observability.logs.logs-max-total-size-mb cap (omit to leave unmanaged)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    def out(text: str, err: bool) -> None:
        if args.agent:
            text = time.strftime("%Y-%m-%d %H:%M:%S ") + text
        print(text, file=sys.stderr if err else sys.stdout, flush=True)

    return run(args, out=out)


if __name__ == "__main__":
    raise SystemExit(main())
