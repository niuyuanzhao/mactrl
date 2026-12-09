"""Managed Canvas LMS CLI (``canvas-api``), run as ``python -m mpcanvas.cli``.

Used directly in a real terminal to enroll, rotate and check the token (``set-token``,
``status``, ``clear-token``) and by local scripts and agent sessions so that neither ever
handles the token: it is read privately from the store and never taken from argv or env.
Results print as JSON on stdout; failures print ``{"ok": false, "code", "error"}`` JSON on
stderr with exit status 1 (argument errors exit 2).
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from .client import CanvasClient, CanvasError, clear_token, save_token

TOKEN_PROMPT = "Enter the new Canvas API Token (no echo, press Enter to confirm): "


class SiteDeclaration(BaseModel):
    """Non-secret Canvas site declaration accepted by ``set-token --site``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    base_url: str
    allowed_hosts: list[str] = []


def _parse_kv(items: list[str] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in items or []:
        if "=" not in item:
            raise CanvasError(f"expected key=value, got: {item!r}", code="bad_arg")
        key, value = item.split("=", 1)
        if key in out:
            current = out[key]
            out[key] = [*current, value] if isinstance(current, list) else [current, value]
        else:
            out[key] = value
    return out


def _read_token_from_tty() -> str:
    """Read the token without echo from the controlling terminal; refuse pipes and non-TTY sessions."""
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
        os.close(fd)
    except OSError as exc:
        raise CanvasError(
            "set-token must run in a real terminal (cannot open /dev/tty); never paste the token into chat "
            "or command-line arguments.", code="no_tty",
        ) from exc
    return getpass.getpass(TOKEN_PROMPT).strip()


def _load_site(path: str | None) -> SiteDeclaration | None:
    if not path:
        return None
    try:
        return SiteDeclaration.model_validate_json(Path(os.path.expanduser(path)).read_text(encoding="utf-8"))
    except (OSError, ValidationError) as exc:
        raise CanvasError(f"cannot load site declaration {path}: {exc}", code="bad_config") from None


def build_parser() -> argparse.ArgumentParser:
    """Build the ``canvas-api`` argument parser (subcommands and flags match the managed CLI contract)."""
    p = argparse.ArgumentParser(
        prog="canvas-api",
        description="Managed Canvas LMS CLI (reads the token privately from ~/.config/canvas-api/token; "
                    "never takes the token in argv).",
    )
    meta = p.add_mutually_exclusive_group()
    meta.add_argument("--claude-fragment", action="store_true",
                      help="Print the declarative Claude Code settings fragment JSON and exit")
    meta.add_argument("--wrapper-manifest", action="store_true",
                      help="Print the standalone wrapper plugin manifest JSON and exit")
    p.add_argument("--check", action="store_true",
                   help="Alias for `canvas-api sync --check` when no subcommand is given")
    sub = p.add_subparsers(dest="cmd", required=False)

    p_sync = sub.add_parser("sync", help="Reconcile Canvas MCP registration, Claude permissions/hook, and site config")
    p_sync.add_argument("--site-config", "--site", dest="site_config",
                        help="Optional site.json declaration with base_url and allowed_hosts")
    p_sync.add_argument("--check", action="store_true", help="Read-only convergence check (exit 1 if changes needed)")
    p_sync.add_argument("--dry-run", action="store_true", help="Report planned changes without writing")
    p_sync.add_argument("--json", action="store_true", help="Emit machine-readable phase result JSON")
    p_sync.add_argument("--no-mcp", action="store_true", help="Skip reconciling the user-scope canvas MCP entry")
    p_sync.add_argument("--uninstall", action="store_true", help="Remove Canvas owned MCP entry, permissions, and hook")
    p_sync.add_argument("--settings", help="Override ~/.claude/settings.json path")
    p_sync.add_argument("--guard-command", help="Override canvas-guard-hook command string")
    p_sync.add_argument("--mcp-command", help="Override canvas-mcp command string")

    p_st = sub.add_parser("status", help="Show configuration status and token fingerprint")
    p_st.add_argument("--verify", action="store_true", help="Live-verify token via GET /api/v1/users/self")

    p_set = sub.add_parser("set-token", help="Interactively store a new Canvas API token via /dev/tty (no echo)")
    p_set.add_argument("--base-url", help="Canvas base URL (default: the stored base URL, or the --site declaration)")
    p_set.add_argument("--allowed-host", action="append", default=[], help="Extra pinned Canvas host (repeatable)")
    p_set.add_argument("--site", "--site-config", dest="site",
                       help="JSON site declaration with base_url and allowed_hosts")
    p_set.add_argument("--no-verify", action="store_true", help="Skip live /api/v1/users/self verification")

    sub.add_parser("clear-token", help="Remove stored Canvas API token")

    p_get = sub.add_parser("get", help="GET /api/v1/...")
    p_get.add_argument("path", help="Relative API path starting with /api/v1/")
    p_get.add_argument("--param", action="append", default=[], help="Query param key=value (repeatable)")
    p_get.add_argument("--paginate", action="store_true", help="Follow Canvas Link rel=next pages")
    p_get.add_argument("--max-pages", type=int, default=20, help="Max pages when --paginate is set")
    p_get.add_argument("--out", help="Write JSON data directly to file")
    p_get.add_argument("--raw-data", action="store_true", help="Print only res['data'] JSON instead of envelope")

    p_wr = sub.add_parser("write", help="POST/PUT/PATCH/DELETE /api/v1/...")
    p_wr.add_argument("method", choices=["POST", "PUT", "PATCH", "DELETE", "post", "put", "patch", "delete"])
    p_wr.add_argument("path", help="Relative API path starting with /api/v1/")
    p_wr.add_argument("--param", action="append", default=[], help="Query param key=value (repeatable)")
    p_wr.add_argument("--json", dest="json_str", help="JSON body string")
    p_wr.add_argument("--json-file", help="Path to JSON body file (or '-' for stdin)")
    p_wr.add_argument("--form", action="append", default=[], help="Form field key=value (repeatable)")
    p_wr.add_argument("--raw-data", action="store_true", help="Print only res['data'] JSON instead of envelope")

    p_dl = sub.add_parser("download", help="Stream-download a Canvas file or attachment to disk")
    p_dl.add_argument("--out", required=True, help="Destination file path")
    p_dl.add_argument("--file-id", type=int, help="Canvas file id")
    p_dl.add_argument("--course-id", type=int, help="Optional Canvas course id (with --file-id)")
    p_dl.add_argument("--url", help="Canvas attachment/file download URL")
    p_dl.add_argument("--overwrite", action="store_true", help="Overwrite destination if it exists")

    p_up = sub.add_parser("upload", help="Canvas 3-step file upload")
    p_up.add_argument("endpoint", help="Upload initiation endpoint ending in /files")
    p_up.add_argument("local_path", help="Local file path to upload")
    p_up.add_argument("--name", help="Remote filename override")
    p_up.add_argument("--content-type", help="MIME content type override")
    p_up.add_argument("--on-duplicate", choices=["overwrite", "rename"], help="Duplicate handling")
    p_up.add_argument("--parent-folder-id", type=int, help="Optional target folder id")
    p_up.add_argument("--extra", action="append", default=[], help="Extra step-1 form field key=value")

    p_gql = sub.add_parser("graphql", help="POST /api/graphql")
    p_gql.add_argument("--query", help="GraphQL query/mutation string")
    p_gql.add_argument("--query-file", help="Path to GraphQL query file")
    p_gql.add_argument("--vars", help="JSON object string of variables")

    p_lti = sub.add_parser("sessionless-launch", help="GET external_tools/sessionless_launch")
    p_lti.add_argument("course_id", type=int, help="Numeric Canvas course id")
    p_lti.add_argument("--tool-id", type=int, help="External tool id")
    p_lti.add_argument("--launch-type", default="course_navigation", help="LTI launch_type")
    p_lti.add_argument("--url", help="Optional tool URL")
    p_lti.add_argument("--assignment-id", type=int, help="Optional assignment id")
    return p


def _print(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _run_sync(args: argparse.Namespace) -> int:
    from .phases import (
        apply_site_config,
        resolve_guard_command,
        resolve_mcp_command,
        sync_claude_settings,
        sync_mcp_entry,
    )
    from .store import default_config_dir, load_config

    check = bool(getattr(args, "check", False) or getattr(args, "dry_run", False))
    uninstall = bool(getattr(args, "uninstall", False))
    no_mcp = bool(getattr(args, "no_mcp", False))
    emit_json = bool(getattr(args, "json", False))
    actions: list[str] = []
    warnings: list[str] = []
    errors: list[str] = []
    changed = False

    if not uninstall:
        site_status, site_actions, site_notes = apply_site_config(getattr(args, "site_config", None), check=check)
        actions.extend(site_actions)
        if site_status == "failed":
            errors.extend(site_notes)
        else:
            warnings.extend(site_notes)
            changed = changed or site_status == "changed"
        if not errors:
            try:
                load_config(default_config_dir())
            except CanvasError as exc:
                errors.append(str(exc))

    if not errors and not no_mcp:
        mcp_cmd = getattr(args, "mcp_command", None)
        mcp_status, mcp_msgs = sync_mcp_entry(check=check, uninstall=uninstall, command=mcp_cmd)
        if mcp_status == "failed":
            errors.extend(mcp_msgs)
        else:
            changed = changed or mcp_status == "changed"
            actions.extend(mcp_msgs)

    if not errors:
        settings_override = getattr(args, "settings", None)
        settings_path = Path(settings_override).expanduser() if settings_override else None
        guard_cmd = getattr(args, "guard_command", None) or resolve_guard_command()
        st_status, st_msgs = sync_claude_settings(
            settings_path=settings_path,
            guard_command=guard_cmd,
            check=check,
            uninstall=uninstall,
        )
        if st_status == "failed":
            errors.extend(st_msgs)
        else:
            changed = changed or st_status == "changed"
            actions.extend(st_msgs)

    if not errors and not uninstall:
        if not (default_config_dir() / "token").exists():
            warnings.append("Canvas API token is not stored yet; run `canvas-api set-token` in your own terminal.")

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
            print(f"canvas: {line}", file=sys.stderr)
    if errors:
        return 1
    if getattr(args, "check", False) and not getattr(args, "dry_run", False) and changed:
        return 1
    return 0


def _run(args: argparse.Namespace, client: CanvasClient) -> int:
    if args.cmd == "sync":
        return _run_sync(args)
    if args.cmd == "status":
        res = client.status(verify=args.verify)
        _print(res)
        return 0 if res.get("configured") else 1
    if args.cmd == "set-token":
        site = _load_site(args.site)
        token = _read_token_from_tty()
        hosts = [*(site.allowed_hosts if site else []), *args.allowed_host]
        _print(save_token(token, base_url=args.base_url or (site.base_url if site else None),
                          allowed_hosts=hosts, verify=not args.no_verify))
        return 0
    if args.cmd == "clear-token":
        _print(clear_token())
        return 0
    if args.cmd == "get":
        res = client.request("GET", args.path, params=_parse_kv(args.param), paginate=args.paginate,
                             max_pages=args.max_pages)
        if args.out:
            dest = Path(os.path.expanduser(args.out)).resolve()
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(json.dumps(res.get("data"), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            summary = {k: v for k, v in res.items() if k != "data"}
            summary["saved_to"] = str(dest)
            if isinstance(res.get("data"), list) and "count" not in summary:
                summary["count"] = len(res["data"])
            _print(summary)
        else:
            _print(res.get("data") if args.raw_data else res)
        return 0
    if args.cmd == "write":
        if args.json_str is not None and args.json_file is not None:
            raise CanvasError("use only one of --json or --json-file", code="bad_arg")
        json_body = None
        if args.json_str is not None:
            json_body = json.loads(args.json_str)
        elif args.json_file is not None:
            raw = sys.stdin.read() if args.json_file == "-" else Path(args.json_file).read_text(encoding="utf-8")
            json_body = json.loads(raw)
        res = client.request(args.method.upper(), args.path, params=_parse_kv(args.param), json_body=json_body,
                             form_body=_parse_kv(args.form) if args.form else None)
        _print(res.get("data") if args.raw_data else res)
        return 0
    if args.cmd == "download":
        _print(client.download_file(args.out, file_id=args.file_id, course_id=args.course_id, url=args.url,
                                    overwrite=args.overwrite))
        return 0
    if args.cmd == "upload":
        _print(client.upload_file(args.endpoint, args.local_path, name=args.name, content_type=args.content_type,
                                  on_duplicate=args.on_duplicate, parent_folder_id=args.parent_folder_id,
                                  extra_params=_parse_kv(args.extra) or None))
        return 0
    if args.cmd == "graphql":
        query = Path(args.query_file).read_text(encoding="utf-8") if args.query_file else args.query
        if not query:
            raise CanvasError("specify --query or --query-file", code="bad_arg")
        _print(client.graphql(query, variables=json.loads(args.vars) if args.vars else None))
        return 0
    # sessionless-launch: the launch URL is a one-time credential, so it never reaches stdout.
    res = client.sessionless_launch(args.course_id, tool_id=args.tool_id, launch_type=args.launch_type, url=args.url,
                                    assignment_id=args.assignment_id)
    res.pop("url", None)
    _print(res)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse arguments, run one subcommand and map failures to JSON on stderr with exit status 1."""
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] == ["uninstall"]:
        raw = ["sync", "--uninstall", *raw[1:]]
    parser = build_parser()
    args = parser.parse_args(raw)
    if args.claude_fragment:
        from .manifest import claude_settings_fragment
        _print(claude_settings_fragment())
        return 0
    if args.wrapper_manifest:
        from .manifest import wrapper_manifest
        _print(wrapper_manifest())
        return 0
    if not args.cmd:
        if args.check:
            args = parser.parse_args(["sync", "--check"])
        else:
            parser.error("a subcommand is required (or pass --claude-fragment / --wrapper-manifest / --check)")
    try:
        if args.cmd == "sync":
            return _run_sync(args)
        return _run(args, CanvasClient())
    except CanvasError as exc:
        err: dict[str, Any] = {"ok": False, "code": exc.code, "error": str(exc)}
        if exc.status is not None:
            err["status"] = exc.status
        print(json.dumps(err, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    except Exception as exc:
        print(json.dumps({"ok": False, "code": "unexpected_error", "error": f"{type(exc).__name__}: {exc}"},
                         ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
