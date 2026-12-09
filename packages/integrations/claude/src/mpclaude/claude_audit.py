"""Read-only Claude Code audits: model/route drift and keybinding warnings.

``model-drift`` checks three silent chains: tier env vars in settings.json must name gateway
routes, route candidates must exist in the upstream catalog, and catalog additions/removals are
reported against a rolling baseline. An unreachable or empty catalog is reported as "not
checked" and never rewrites the baseline; the first run only creates the baseline.

``keybindings`` starts ``claude --debug`` in a pseudo-terminal inside an empty temporary
directory (it stops at the folder-trust prompt, so no request is sent), waits for the
``[keybindings]`` lines in the new debug log, and reports WARN/ERROR lines. Both audits always
exit 0 and print nothing when there is nothing to report.
"""

from __future__ import annotations

import argparse
import json
import os
import pty
import re
import select
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

import httpx
import yaml

from mpcore.fs import write_file_locked

from .paths import state_dir
from .settings import config_dir

DEFAULT_CATALOG_URL = "http://127.0.0.1:9223/__catalog"
_TIER_KEY = re.compile(r"^ANTHROPIC_DEFAULT_[A-Z0-9]+_MODEL$")
_SUFFIX = re.compile(r"\[[^\[\]]*\]$")
KEYBINDINGS_READY = "[keybindings] KeybindingSetup initialized"


def load_routes(path: Path) -> tuple[dict[str, list[str]] | None, str]:
    """Gateway routes file -> ({route: [catalog ids]}, error); effort suffixes like ``(high)`` are dropped."""
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        return None, f"cannot read routes file ({str(exc)[:80]})"
    routes = (doc or {}).get("routes") if isinstance(doc, dict) else None
    if not isinstance(routes, dict) or not routes:
        return None, "routes file has no routes block"
    out: dict[str, list[str]] = {}
    for name, items in routes.items():
        candidates = []
        for item in items or []:
            model = item if isinstance(item, str) else (item.get("upstream") or item.get("model")
                                                       if isinstance(item, dict) else None)
            if isinstance(model, str) and model:
                candidates.append(model.split("(", 1)[0])
        out[str(name)] = candidates
    return out, ""


def load_tiers(settings: Path) -> tuple[dict[str, str] | None, str]:
    """settings.json env ``ANTHROPIC_DEFAULT_<TIER>_MODEL`` -> route names, ``[1M]``-style suffix stripped."""
    try:
        env = (json.loads(settings.read_text(encoding="utf-8")) or {}).get("env") or {}
    except (OSError, ValueError) as exc:
        return None, f"cannot read settings.json ({str(exc)[:80]})"
    return {key: _SUFFIX.sub("", value) for key, value in env.items()
            if _TIER_KEY.match(key) and isinstance(value, str)}, ""


def load_catalog(url: str, *, transport: httpx.BaseTransport | None = None) -> tuple[list[str] | None, str]:
    """Upstream catalog ids via the gateway; an empty catalog counts as unavailable."""
    try:
        with httpx.Client(transport=transport, timeout=20.0) as client:
            response = client.get(url)
            response.raise_for_status()
            doc = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        return None, f"cannot fetch the model catalog ({str(exc)[:80]})"
    models = doc.get("models") if isinstance(doc, dict) else None
    ids = sorted({item["id"] for item in models or [] if isinstance(item, dict) and item.get("id")})
    if not ids:
        return None, "the gateway returned an empty catalog"
    return ids, ""


def model_drift(settings: Path, routes_file: Path, baseline: Path, catalog_url: str, *,
                transport: httpx.BaseTransport | None = None,
                dry_run: bool = False) -> tuple[list[str], list[str]]:
    """Return (findings, notes); writes the baseline only from a non-empty catalog that changed (skipped on dry_run)."""
    findings: list[str] = []
    notes: list[str] = []
    routes, route_error = load_routes(routes_file)
    tiers, tier_error = load_tiers(settings)
    if route_error or tier_error or routes is None or tiers is None:
        notes.append(route_error or tier_error)
    else:
        for key, route in sorted(tiers.items()):
            if route not in routes:
                findings.append(f"{key} names route `{route}`, which the routes file does not define; the gateway "
                                "forwards it as a raw upstream model without candidates, cooldowns or effort.")
        spare = [name for name in routes if name not in set(tiers.values())]
        if spare:
            notes.append(f"{len(spare)} routes have no tier pointing at them: " + ", ".join(spare))
    catalog, catalog_error = load_catalog(catalog_url, transport=transport)
    if catalog is None:
        notes.append(catalog_error + "; upstream not checked (baseline unchanged)")
        return findings, notes
    if routes:
        known = set(catalog)
        ghosts = sorted({c for cands in routes.values() for c in cands if c not in known})
        if ghosts:
            findings.append(f"{len(ghosts)} route candidates are not in the upstream catalog: " + ", ".join(ghosts)
                            + "; they fail upstream and every retry falls back silently.")
    try:
        old = json.loads(baseline.read_text(encoding="utf-8")).get("models")
    except (OSError, ValueError, AttributeError):
        old = None
    if old is None:
        verb = "would create" if dry_run else "created"
        notes.append(f"{verb} the model baseline ({len(catalog)} models); drift is reported from the next run")
    else:
        added = [m for m in catalog if m not in old]
        gone = [m for m in old if m not in catalog]
        if added:
            findings.append(f"upstream added {len(added)} models: " + ", ".join(added))
        if gone:
            findings.append(f"upstream removed {len(gone)} models: " + ", ".join(gone)
                            + "; candidates using them fall back silently.")
    if not dry_run and old != catalog:
        write_file_locked(baseline, (json.dumps({"models": catalog}, indent=2, ensure_ascii=False) + "\n").encode(),
                          file_mode=0o644)
    return findings, notes


def keybinding_warnings(claude_bin: str, debug_dir: Path, *, timeout: float = 25.0,
                        clock: Callable[[], float] = time.monotonic) -> list[str] | None:
    """Run ``claude --debug`` in a pty and return WARN/ERROR keybinding lines, or None when unobserved."""
    before = set(debug_dir.glob("*.txt")) if debug_dir.is_dir() else set()
    work = Path(tempfile.mkdtemp(prefix="kbcheck-"))
    master, slave = pty.openpty()
    try:
        proc = subprocess.Popen([claude_bin, "--debug"], cwd=work, stdin=slave, stdout=slave, stderr=slave,
                                close_fds=True, start_new_session=True)
    except OSError:
        os.close(master)
        os.close(slave)
        shutil.rmtree(work, ignore_errors=True)
        return None
    os.close(slave)
    lines: list[str] | None = None
    deadline = clock() + timeout
    try:
        while clock() < deadline and lines is None:
            ready, _, _ = select.select([master], [], [], 0.3)
            if ready:
                try:
                    os.read(master, 65536)
                except OSError:
                    break
            for log in (set(debug_dir.glob("*.txt")) if debug_dir.is_dir() else set()) - before:
                try:
                    text = log.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if KEYBINDINGS_READY in text:
                    lines = [line for line in text.splitlines() if "[keybindings]" in line]
                    break
    finally:
        try:
            os.killpg(proc.pid, 9)
        except ProcessLookupError:
            pass
        proc.wait(timeout=5)
        os.close(master)
        shutil.rmtree(work, ignore_errors=True)
    if lines is None:
        return None
    out = []
    for line in lines:
        if "[WARN]" in line or "[ERROR]" in line:
            index = line.find("[keybindings]")
            out.append(line[index + len("[keybindings]"):].strip() if index >= 0 else line.strip())
    return out


def main(argv: list[str] | None = None) -> int:
    from .integration_settings import resolve_settings

    parser = argparse.ArgumentParser(prog="mpclaude-audit", description="Read-only Claude Code audits.")
    sub = parser.add_subparsers(dest="command", required=True)
    drift = sub.add_parser("model-drift")
    drift.add_argument("--settings", type=Path)
    drift.add_argument("--routes", type=Path, help="gateway routes.yaml (default from MPCLAUDE_SETTINGS)")
    drift.add_argument("--baseline", type=Path)
    drift.add_argument("--catalog-url", default=None)
    drift.add_argument("--dry-run", action="store_true", help="Report drift without creating or updating the baseline.")
    drift.add_argument("--verbose", action="store_true")
    drift.add_argument("--json", action="store_true")
    keys = sub.add_parser("keybindings")
    keys.add_argument("--claude", default=shutil.which("claude") or "claude")
    keys.add_argument("--config-dir", type=Path)
    keys.add_argument("--timeout", type=float, default=25.0)
    keys.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "model-drift":
        integration = resolve_settings()
        routes_path = args.routes or integration.gateway_routes
        if routes_path is None:
            msg = "gateway_routes is not configured in the Claude integration settings"
            if args.json:
                print(json.dumps({"status": "skipped", "message": msg, "actions": [], "warnings": []}, ensure_ascii=False))
            else:
                print(msg)
            return 0
        catalog_url = args.catalog_url or (integration.gateway_url + "/__catalog")
        findings, notes = model_drift(
            args.settings or config_dir() / "settings.json",
            routes_path,
            args.baseline or state_dir() / "model-baseline.json",
            catalog_url,
            dry_run=args.dry_run,
        )
        if args.json:
            unchecked = [note for note in notes if "not checked" in note or note.startswith("cannot")]
            print(json.dumps({"status": "ok", "actions": [], "warnings": [*findings, *unchecked]}, ensure_ascii=False))
            return 0
        if findings:
            print("Claude model/route drift:")
            for line in findings:
                print("  - " + line)
        for note in notes:
            if findings or args.verbose or "not checked" in note or note.startswith("cannot"):
                print("  * " + note)
        return 0
    base = args.config_dir or config_dir()
    if not (base / "keybindings.json").is_file() or not shutil.which(args.claude):
        if args.json:
            print(json.dumps({"status": "ok", "actions": [], "warnings": []}, ensure_ascii=False))
        return 0
    warnings = keybinding_warnings(args.claude, base / "debug", timeout=args.timeout)
    if args.json:
        if warnings is None:
            print(json.dumps({
                "status": "ok",
                "actions": [],
                "warnings": ["no [keybindings] result from claude --debug; not checked this time"],
            }, ensure_ascii=False))
        else:
            print(json.dumps({"status": "ok", "actions": [], "warnings": warnings}, ensure_ascii=False))
        return 0
    if warnings is None:
        print("Keybinding audit: no [keybindings] result from claude --debug (version change or timeout); "
              "not checked this time.")
    elif warnings:
        print(f"Keybinding configuration has {len(warnings)} warnings ({base / 'keybindings.json'}):")
        for line in warnings:
            print("    " + line)
        print("  The file is a merge layer: keep only entries that differ from the defaults.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
