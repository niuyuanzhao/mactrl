"""CPA maintenance chores: restart on upgrade, request-body leftover sweep, OpenCode session header.

* ``restart-if-changed`` restarts the Homebrew service when the installed formula version differs
  from the last recorded one (Homebrew Bundle's ``restart_service: :changed``).
* ``sweep`` removes request-body temp folders CPA leaves in ``<auth>/logs`` when it is restarted
  mid-request. A folder is a leftover only if its newest change predates the oldest running CPA
  process; unexpected contents are counted and left alone; output has counts and sizes only.
* ``opencode-session`` maps the client's ``x-opencode-session`` header on CPA's ``opencode``
  OpenAI-compatibility providers, inserting lines without reformatting the rest of the file.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import yaml

from mpcore.fs import write_file_locked
from mpcore.process import run_argv
from mpcore.resource import ManifestError, owned_yaml_edit

from . import state_dir
from .cpa_config import write_config

DEFAULT_PREFIX = Path("/opt/homebrew")
SERVICE = "cliproxyapi"
_LEFTOVER_DIR = re.compile(r"request-log-parts-request-body-\d+")
_LEFTOVER_FILE = re.compile(r"body-\d+\.tmp")
SESSION_HEADER = "x-opencode-session"
SESSION_TEMPLATE = "$X-Opencode-Session"
OPENAI_COMPAT = "openai-compatibility"


# ── Service restart ─────────────────────────────────────────────────────

def installed_version(prefix: Path, formula: str = SERVICE) -> str | None:
    """Installed formula version from the ``opt`` link (``Cellar/<formula>/<version>``), or None."""
    target = Path(os.path.realpath(prefix / "opt" / formula))
    return target.name if target.parent.name == formula and target.is_dir() else None


def restart_service(brew: str, service: str = SERVICE) -> None:
    """``brew services restart <service>``; raises OSError with the exit code on failure."""
    result = run_argv([brew, "services", "restart", service], timeout=120)
    if result.timed_out or result.returncode != 0:
        raise OSError(f"brew services restart {service} failed (exit {result.returncode}).")


def restart_if_changed(prefix: Path, record: Path, *, brew: str, service: str = SERVICE,
                       restart: Callable[[str, str], None] = restart_service) -> str:
    """Restart when the installed version changed since the record; return the outcome code."""
    version = installed_version(prefix, service)
    if version is None:
        return "not_installed"
    try:
        previous = json.loads(record.read_text(encoding="utf-8")).get("version")
    except (OSError, ValueError, AttributeError):
        previous = None
    if previous == version:
        return "unchanged"
    if previous is not None:
        restart(brew, service)
    write_file_locked(record, (json.dumps({"version": version}) + "\n").encode(), file_mode=0o644)
    return "restarted" if previous is not None else "recorded"


# ── Leftover sweep ──────────────────────────────────────────────────────

def cpa_started_at(process: str = SERVICE) -> float | None:
    """Start time of the oldest running process named ``process`` (seconds), or None."""
    pids = run_argv(["/usr/bin/pgrep", "-x", process], timeout=10).stdout.decode().split()
    starts = []
    for pid in pids:
        result = run_argv(["/bin/ps", "-o", "lstart=", "-p", pid], timeout=10, env={**os.environ, "LC_ALL": "C"})
        try:
            starts.append(time.mktime(time.strptime(result.stdout.decode().strip(), "%a %b %d %H:%M:%S %Y")))
        except ValueError:
            continue
    return min(starts) if starts else None


def _inspect_leftover(path: Path) -> tuple[float, int, bool]:
    newest, size, ok = path.lstat().st_mtime, 0, True
    for root, dirs, files in os.walk(path):
        if dirs:
            ok = False
        for name in files:
            st = os.lstat(os.path.join(root, name))
            newest, size = max(newest, st.st_mtime), size + st.st_size
            ok = ok and bool(_LEFTOVER_FILE.fullmatch(name))
    return newest, size, ok


def sweep_leftovers(auth_dir: Path, started: float | None) -> dict[str, int]:
    """Remove request-body folders older than the running CPA; return removed/freed/odd counts."""
    logs = auth_dir / "logs"
    result = {"removed": 0, "freed": 0, "odd": 0}
    if not logs.is_dir() or started is None:
        return result
    for entry in sorted(logs.iterdir()):
        if not _LEFTOVER_DIR.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
            continue
        newest, size, ok = _inspect_leftover(entry)
        if newest >= started:
            continue
        if not ok:
            result["odd"] += 1
            continue
        shutil.rmtree(entry)
        result["removed"] += 1
        result["freed"] += size
    return result


# ── OpenCode session header ─────────────────────────────────────────────

def _locate_providers_path(document: dict[str, Any]) -> tuple[tuple[str, ...] | None, list[Any]]:
    """The openai-compatibility path and list CPA reads (v8 ``api-keys.`` wins); raise if misplaced."""
    api_keys = document.get("api-keys")
    if isinstance(api_keys, dict) and OPENAI_COMPAT in api_keys:
        path: tuple[str, ...] | None = ("api-keys", OPENAI_COMPAT)
        raw = api_keys.get(OPENAI_COMPAT)
    elif OPENAI_COMPAT in document:
        path, raw = (OPENAI_COMPAT,), document.get(OPENAI_COMPAT)
    else:
        path, raw = None, None
    known = {("api-keys", OPENAI_COMPAT), (OPENAI_COMPAT,)}

    def stray(value: Any, trail: tuple[str, ...]) -> bool:
        if isinstance(value, dict):
            return any((k == OPENAI_COMPAT and trail + (str(k),) not in known) or stray(v, trail + (str(k),))
                       for k, v in value.items())
        if isinstance(value, list):
            return any(stray(v, trail + ("[]",)) for v in value)
        return False

    if stray(document, ()):
        raise ValueError("openai_compatibility_at_unknown_location")
    if path is None or raw is None:
        return path, []
    if not isinstance(raw, list):
        raise ValueError("providers_not_a_list")
    return path, raw


def _validate_provider_session_headers(provider: dict[str, Any]) -> bool:
    """Validate an ``opencode`` provider's headers; return True if session mapping must be added."""
    headers = provider.get("headers") or {}
    if not isinstance(headers, dict):
        raise ValueError("provider_headers_not_a_mapping")
    matches = [k for k in headers if str(k).lower() == SESSION_HEADER]
    if len(matches) > 1:
        raise ValueError("duplicate_session_header")
    if matches:
        if headers[matches[0]] != SESSION_TEMPLATE:
            raise ValueError("existing_session_mapping_differs")
        return False
    for field in ("api-key-entries", "keys"):
        listed = provider.get(field) or []
        if not isinstance(listed, list):
            raise ValueError("provider_credentials_not_a_list")
        for entry in listed:
            key_headers = entry.get("headers") or {} if isinstance(entry, dict) else {}
            if not isinstance(key_headers, dict):
                raise ValueError("credential_headers_not_a_mapping")
            if any(str(n).lower() == SESSION_HEADER and v != SESSION_TEMPLATE for n, v in key_headers.items()):
                raise ValueError("credential_session_mapping_differs")
    return True


def patch_opencode_session(text: str) -> tuple[str, int]:
    """Insert the session header mapping for every ``prefix: opencode`` provider; return (text, count)."""
    document = yaml.safe_load(text)
    if not isinstance(document, dict):
        raise ValueError("config_not_a_mapping")
    path, providers = _locate_providers_path(document)
    if path is None or not providers:
        return text, 0
    count = 0

    def _patch(node: Any, start: int, end: int) -> str:
        nonlocal count
        if not isinstance(node, yaml.SequenceNode):
            raise ValueError("providers_not_a_list")
        edits: list[tuple[int, str]] = []
        for provider, item in zip(providers, node.value):
            if not isinstance(provider, dict) or provider.get("prefix") != "opencode":
                continue
            count += 1
            if not isinstance(item, yaml.MappingNode) or item.flow_style:
                raise ValueError("unsupported_provider_yaml_style")
            if not _validate_provider_session_headers(provider):
                continue
            pairs = {k.value: (k, v) for k, v in item.value}
            if "headers" in pairs:
                value = pairs["headers"][1]
                if not isinstance(value, yaml.MappingNode) or value.flow_style:
                    raise ValueError("unsupported_headers_yaml_style")
                if not value.value:
                    raise ValueError("empty_headers_node")
                column = value.value[0][0].start_mark.column
                line_start = text.rfind("\n", 0, value.value[0][0].start_mark.index) + 1
                edits.append((line_start - start, " " * column + SESSION_HEADER + ': "' + SESSION_TEMPLATE + '"\n'))
            else:
                key = pairs["prefix"][0]
                column = key.start_mark.column
                line_start = text.rfind("\n", 0, key.start_mark.index) + 1
                if text[line_start:key.start_mark.index].strip():
                    raise ValueError("prefix_on_sequence_start")
                edits.append((line_start - start, " " * column + "headers:\n" + " " * (column + 2)
                              + SESSION_HEADER + ': "' + SESSION_TEMPLATE + '"\n'))
        out = text[start:end]
        for rel, addition in sorted(edits, reverse=True):
            out = out[:rel] + addition + out[rel:]
        return out

    try:
        edited = owned_yaml_edit(text, key_path=path, patch_fn=_patch).text
    except ManifestError:
        raise ValueError("patch_changed_unrelated_config") from None
    return edited, count


def ensure_opencode_session(conf: Path, *, check: bool = False) -> tuple[str, int]:
    """Apply the session mapping; return (outcome, providers). Backups are 0600 next to the config."""
    if not conf.is_file():
        return "not_installed", 0
    before = conf.read_bytes()
    text = before.decode()
    after, count = patch_opencode_session(text)
    if count == 0:
        _, entries = _locate_providers_path(yaml.safe_load(text))
        return ("no_opencode_provider" if entries else "unchanged"), len(entries)
    if after.encode() == before:
        return "unchanged", count
    if check:
        return "update_needed", count
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup = conf.with_name(conf.name + ".bak-session-" + stamp)
    write_file_locked(backup, before, mode="create_exclusive", file_mode=0o600)
    write_config(conf, text, after)
    return "updated", count


# ── CLI ─────────────────────────────────────────────────────────────────

def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ucp-cpa-chores", description="CPA maintenance chores.")
    sub = parser.add_subparsers(dest="command", required=True)
    restart = sub.add_parser("restart-if-changed")
    restart.add_argument("--prefix", type=Path, default=DEFAULT_PREFIX)
    restart.add_argument("--record", type=Path, default=state_dir() / "cpa" / "cliproxyapi-version.json")
    restart.add_argument("--brew", default=shutil.which("brew") or str(DEFAULT_PREFIX / "bin" / "brew"))
    sweep = sub.add_parser("sweep")
    sweep.add_argument("--auth-dir", type=Path, default=Path(os.environ.get("CPA_AUTH_DIR") or Path.home() / ".cli-proxy-api"))
    sweep.add_argument("--process", default=SERVICE)
    session = sub.add_parser("opencode-session")
    session.add_argument("--config", type=Path, default=Path(os.environ.get("CPA_CONF") or "/opt/homebrew/etc/cliproxyapi.conf"))
    session.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "restart-if-changed":
        try:
            outcome = restart_if_changed(args.prefix, args.record, brew=args.brew)
        except OSError as exc:
            print(f"CPA restart: {exc}", file=sys.stderr)
            return 1
        if outcome == "restarted":
            print(f"{SERVICE} was upgraded; service restarted.")
        return 0
    if args.command == "sweep":
        result = sweep_leftovers(args.auth_dir, cpa_started_at(args.process))
        if result["removed"]:
            print(f"CPA: removed {result['removed']} request-body folders left before the last restart "
                  f"({result['freed'] / 1048576:.1f} MB of request text).")
        if result["odd"]:
            print(f"CPA: {result['odd']} leftover request-body folders contain unexpected entries and were kept; "
                  f"inspect {args.auth_dir / 'logs'}.", file=sys.stderr)
        return 0
    try:
        outcome, count = ensure_opencode_session(args.config, check=args.check)
    except (ValueError, OSError, yaml.YAMLError) as exc:
        code = str(exc) if isinstance(exc, ValueError) and str(exc).replace("_", "").isalnum() else type(exc).__name__
        print("OpenCode session mapping failed: " + code, file=sys.stderr)
        return 1
    messages = {"not_installed": "OpenCode session mapping: CPA not installed; skipped",
                "no_opencode_provider": f"OpenCode session mapping: WARNING: {count} openai-compatibility entries, "
                                        "none with prefix opencode; no session mapping applied",
                "unchanged": f"OpenCode session mapping: unchanged; providers={count}",
                "update_needed": f"OpenCode session mapping: update needed; providers={count}",
                "updated": f"OpenCode session mapping: updated; providers={count}; hot reload, no restart"}
    print(messages[outcome])
    return 1 if outcome == "update_needed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
