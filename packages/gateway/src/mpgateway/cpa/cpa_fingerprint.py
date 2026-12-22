"""`mpclaude-cpa-fingerprint`: keep CPA's Claude client fingerprint equal to the local Claude Code.

CPA sends Anthropic the fingerprint in ``upstream.claude.header-defaults``. A client whose version,
package version and runtime version do not match that baseline exactly is treated as unmeasured and
falls back to CPA's built-in old baseline, which upstream then rejects for newer models. So after
every Claude Code upgrade the measured fingerprint is written to CPA and CPA is restarted.

Measurement: a one-shot loopback listener receives one real request from ``claude -p`` (pointed at
it through ``--settings``; an env var would be overridden by settings.json) and answers 400, so no
upstream call or quota is spent. A second artifact, the gateway's client baseline JSON, is written
in place (it is a single-file bind mount) only when its content changes.

Rules: an unchanged fingerprint writes nothing and restarts nothing; only the v8 location is
edited (a missing block is an error, never appended); the CPA config is not backed up (it holds
tokens) and is read back before restarting; probe failures warn and leave the config untouched.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from mpcore.fs import write_file_locked
from mpcore.process import run_argv

from .cpa_chores import SERVICE, restart_service
from .cpa_config import CpaConfigError, locate_scalars, set_scalars, write_config

HEADER_PATH = ("upstream", "claude", "header-defaults")
FINGERPRINT_KEYS = ("user-agent", "package-version", "runtime-version")
_WANTED_HEADERS = {"user-agent": "ua", "x-stainless-package-version": "pkg", "x-stainless-runtime-version": "rt",
                   "x-stainless-os": "os", "x-stainless-arch": "arch", "x-stainless-timeout": "timeout"}
VERSION_WAIT_S = 8.0
PROBE_TIMEOUT_S = 30.0
DEFAULT_CONF = "/opt/homebrew/etc/cliproxyapi.conf"


@dataclass(frozen=True)
class FingerprintOptions:
    """Typed CLI options shared by standalone ``mpclaude-cpa-fingerprint``, ``ucp-ctl cpa``, and CPA phases."""

    conf: Path | None = None
    baseline: Path | None = None
    claude: str | None = None
    brew: str | None = None
    no_restart: bool = False
    dry_run: bool = False


def add_fingerprint_options(
    parser: argparse.ArgumentParser, *, default_conf: Path | None = None, default_baseline: Path | None = None,
    default_claude: str | None = None, default_brew: str | None = None, include_dry_run: bool = False,
) -> argparse.ArgumentParser:
    """Register the shared CPA fingerprint CLI flags onto ``parser``."""
    parser.add_argument("--conf", type=Path, default=default_conf, help="CPA config path override.")
    parser.add_argument("--baseline", type=Path, default=default_baseline, help="Gateway client baseline JSON override.")
    parser.add_argument("--claude", default=default_claude, help="Claude Code binary path override.")
    parser.add_argument("--brew", default=default_brew, help="Homebrew binary path override.")
    parser.add_argument("--no-restart", action="store_true", help="Do not restart CPA after updating fingerprint.")
    if include_dry_run:
        parser.add_argument("--dry-run", action="store_true", help="Report without measuring or mutating CPA config.")
        parser.add_argument("--check", action="store_true", help="Alias for --dry-run.")
    return parser


def fingerprint_options_from_namespace(parsed: argparse.Namespace) -> FingerprintOptions:
    """Convert a parsed argparse namespace into a typed :class:`FingerprintOptions`."""
    return FingerprintOptions(
        conf=parsed.conf, baseline=parsed.baseline, claude=parsed.claude, brew=parsed.brew,
        no_restart=bool(parsed.no_restart),
        dry_run=bool(getattr(parsed, "dry_run", False) or getattr(parsed, "check", False)),
    )


class ProbeError(RuntimeError):
    """The fingerprint could not be measured; the message names the failing layer."""


def claude_runs(claude: str, *, timeout: float = VERSION_WAIT_S) -> bool:
    """Whether ``claude --version`` answers within ``timeout`` (a Gatekeeper prompt hangs forever)."""
    result = run_argv([claude, "--version"], timeout=timeout)
    return not result.timed_out and result.returncode == 0


def ensure_runnable(claude: str, *, runs: Callable[[str], bool] = claude_runs) -> bool:
    """Clear the quarantine attribute once if the binary does not start; return whether it runs."""
    if runs(claude):
        return True
    real = os.path.realpath(claude)
    run_argv(["/usr/bin/xattr", "-dr", "com.apple.quarantine", real, os.path.dirname(real)], timeout=30)
    return runs(claude)


def measure(claude: str, *, timeout: float = PROBE_TIMEOUT_S) -> dict[str, str]:
    """Capture the fingerprint headers Claude Code sends to a loopback listener."""
    got: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - stdlib handler name
            for header, name in _WANTED_HEADERS.items():
                value = self.headers.get(header)
                if value:
                    got[name] = value
            body = b'{"type":"error","error":{"type":"invalid_request_error","message":"fp-probe"}}'
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory(prefix="mpclaude-fp-") as work:
            settings = Path(work) / "settings.json"
            settings.write_text(json.dumps({"env": {
                "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_address[1]}",
                "ANTHROPIC_AUTH_TOKEN": "fp-probe"}}))
            result = run_argv([claude, "-p", "ping", "--settings", str(settings)], timeout=timeout, cwd=work)
        if result.timed_out:
            raise ProbeError(f"probe timed out after {timeout:g}s (listener saw {len(got)} headers)")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    if "ua" not in got:
        raise ProbeError("no request reached the probe listener")
    got["ua"] = got["ua"].replace("(external, sdk-cli)", "(external, cli)")
    if not got.get("pkg") or not got.get("rt"):
        raise ProbeError("incomplete fingerprint headers")
    return got


def wanted_defaults(fp: Mapping[str, str]) -> list[tuple[str, str]]:
    return [("user-agent", fp["ua"]), ("package-version", fp["pkg"]), ("runtime-version", fp["rt"]),
            ("os", fp.get("os") or "MacOS"), ("arch", fp.get("arch") or "arm64"),
            ("timeout", fp.get("timeout") or "600")]


def sync_baseline(path: Path, fp: Mapping[str, str], *, today: str | None = None) -> str:
    """Write the gateway client baseline in place when it differs; return wrote|same|nodir|isdir."""
    if not path.parent.is_dir():
        return "nodir"
    want = {"user_agent": fp["ua"], "package_version": fp["pkg"], "runtime_version": fp["rt"],
            "measured_at": today or datetime.date.today().isoformat(), "source": "mpclaude-cpa-fingerprint"}
    if path.is_dir():
        try:
            path.rmdir()
        except OSError:
            return "isdir"
    try:
        current = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        current = None
    if isinstance(current, dict) and all(current.get(k) == v for k, v in want.items()
                                         if k not in ("measured_at", "source")):
        return "same"
    write_file_locked(path, (json.dumps(want, ensure_ascii=False, indent=2) + "\n").encode(),
                      mode="bind_mount_inplace", file_mode=0o644)
    return "wrote"


def _legacy_header_defaults_present(text: str) -> bool:
    return re.search(r"(?m)^claude-header-defaults:", text) is not None


def sync_header_defaults(conf: Path, fp: Mapping[str, str]) -> tuple[str, dict[str, Any]]:
    """Update the v8 header-defaults block; return ('unchanged'|'written', {key: (old, new)})."""
    text = conf.read_text(encoding="utf-8")
    want = wanted_defaults(fp)
    _, _, current, _, _ = locate_scalars(text, HEADER_PATH, [key for key, _ in want])
    if all(current.get(key) == value for key, value in want if key in FINGERPRINT_KEYS):
        return "unchanged", {}
    updated = set_scalars(text, HEADER_PATH, want)
    write_config(conf, text, updated)
    readback = conf.read_text(encoding="utf-8")
    try:
        _, _, back, _, _ = locate_scalars(readback, HEADER_PATH, [key for key, _ in want])
        matched = all(back.get(key) == value for key, value in want)
    except CpaConfigError:
        matched = False
    if not matched:
        write_config(conf, readback, text)
        raise CpaConfigError("read_back_mismatch")
    return "written", {key: (current.get(key), value) for key, value in want if current.get(key) != value}


def run(conf: Path, baseline: Path | None, *, claude: str | None, brew: str, restart: bool,
        out: Callable[[str, bool], None], measure_fn: Callable[[str], dict[str, str]] = measure,
        runnable: Callable[[str], bool] = ensure_runnable,
        restart_fn: Callable[[str, str], None] = restart_service) -> int:
    if not conf.is_file():
        out(f"CPA is not installed ({conf} not found); skipping.", False)
        return 0
    if not claude:
        out("Claude Code is not installed; fingerprint sync skipped (config untouched).", True)
        return 0
    if not runnable(claude):
        out("Claude Code does not start (Gatekeeper is waiting for a confirmation nobody sees); run "
            "`claude --version` once in your own terminal and confirm. Fingerprint sync skipped.", True)
        return 0
    try:
        fp = measure_fn(claude)
    except ProbeError as exc:
        out(f"Cannot measure the Claude Code fingerprint ({exc}); config untouched.", True)
        return 0
    if baseline is not None:
        outcome = sync_baseline(baseline, fp)
        if outcome == "wrote":
            out(f"Gateway client baseline updated ({baseline}).", False)
        elif outcome == "nodir":
            out(f"Baseline directory {baseline.parent} is missing; old-client gate not updated.", True)
        elif outcome == "isdir":
            out(f"{baseline} is a non-empty directory; remove it manually.", True)
    legacy_present = _legacy_header_defaults_present(conf.read_text(encoding="utf-8"))
    try:
        outcome, changes = sync_header_defaults(conf, fp)
    except CpaConfigError as exc:
        out(f"CPA fingerprint not changed: {exc} ({conf}). Only config-version 8 "
            "upstream.claude.header-defaults is maintained; config untouched, CPA not restarted.", True)
        if legacy_present:
            out("Note: a top-level claude-header-defaults block (legacy layout) is present and left untouched.", True)
        return 1
    if legacy_present:
        out("Warning: a stray top-level claude-header-defaults block coexists with config-version 8 "
            "upstream.claude.header-defaults; CPA uses the v8 block and drops the legacy key on save "
            "(left untouched here).", True)
    if outcome == "unchanged":
        out(f"CPA fingerprint already matches the local Claude Code ({fp['ua']}).", False)
        return 0
    for key, (old, new) in changes.items():
        out(f"  {key:<16}{'<none>' if old is None else old}  ->  {new}", False)
    if not restart:
        out("Restart skipped; the new fingerprint applies at the next CPA restart.", False)
        return 0
    try:
        restart_fn(brew, SERVICE)
    except OSError as exc:
        out(f"{exc} Run: brew services restart {SERVICE}", True)
        return 1
    out(f"{SERVICE} restarted with the new fingerprint.", False)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = add_fingerprint_options(
        argparse.ArgumentParser(prog="mpclaude-cpa-fingerprint", description=__doc__.splitlines()[0]),
        default_conf=Path(os.environ.get("CPA_CONF") or DEFAULT_CONF),
        default_claude=shutil.which("claude"),
        default_brew=shutil.which("brew") or "/opt/homebrew/bin/brew",
    )
    opts = fingerprint_options_from_namespace(parser.parse_args(argv))
    no_restart = opts.no_restart or os.environ.get("CPA_FP_NO_RESTART") == "1"

    def out(text: str, err: bool) -> None:
        print(text, file=sys.stderr if err else sys.stdout, flush=True)

    return run(opts.conf or Path(DEFAULT_CONF), opts.baseline, claude=opts.claude,
               brew=opts.brew or "/opt/homebrew/bin/brew", restart=not no_restart, out=out)


if __name__ == "__main__":
    raise SystemExit(main())
