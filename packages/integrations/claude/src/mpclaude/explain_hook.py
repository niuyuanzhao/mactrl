"""ConceptExplain PreToolUse hook: exchange one tool call for a host-minted single-use ticket.

The hook matches only ``mcp__ConceptExplain__handoff_concept_question``. It validates the Claude
payload, checks that its own managed entry is still present in ``settings.json`` (uninstalling
stops ticket exchange immediately), signs the canonical five-field body with the host key and
posts it to the workspace ``/api/explain/handoff/attest`` endpoint. Only a valid ticket produces
``updatedInput: {"handoff_ticket": ...}``; it never writes ``permissionDecision``. Every failure
returns a bare PreToolUse envelope so Claude falls back to its native permission flow. Nothing is
written to stderr; request bodies and tickets are never logged.

Wire contract with the host:
  key file  ``EXPLAIN_HOOK_KEY_FILE``, else ``<WORKSPACE_CACHE_DIR>/explain-hook.key``,
            else ``~/Library/Application Support/mactrl/explain-hook.key`` when present
            (or on creation when legacy keys are absent), else
            ``~/Library/Application Support/macos-platform/explain-hook.key`` when present,
            falling back to ``~/Library/Application Support/workspace/explain-hook.key``;
            created once with mode 0600, ASCII, stripped, at least 32 characters
  headers   ``X-Concept-Hook-Ts`` = decimal unix seconds,
            ``X-Concept-Hook-Sig`` = hex(HMAC-SHA256(key, ts + "\\n" + body))
  body      ``json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False)``
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .settings import settings_path

TOOL_NAME = "mcp__ConceptExplain__handoff_concept_question"
MATCHER = r"^mcp__ConceptExplain__handoff_concept_question$"
EVENT = "PreToolUse"
HOOK_TIMEOUT = 20.0
ATTEST_PATH = "/api/explain/handoff/attest"
DEFAULT_BASE_URL = "http://127.0.0.1:8850"
TS_HEADER = "X-Concept-Hook-Ts"
SIG_HEADER = "X-Concept-Hook-Sig"
MAX_STDIN = 64 * 1024
MAX_PATH = 4096
ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,256}$")
TICKET_RE = re.compile(r"^[A-Za-z0-9_-]{16,256}$")
_LOOPBACK_BASE_RE = re.compile(r"^http://127\.0\.0\.1:[0-9]{1,5}$")


def endpoint(env: Mapping[str, str] | None = None) -> str:
    """Attest URL: a loopback ``WORKSPACE_MCP_BASE_URL`` override or the default workspace port."""
    source = os.environ if env is None else env
    base = (source.get("WORKSPACE_MCP_BASE_URL") or "").rstrip("/")
    return f"{base if _LOOPBACK_BASE_RE.fullmatch(base) else DEFAULT_BASE_URL}{ATTEST_PATH}"


KEY_FILE_ENV = "EXPLAIN_HOOK_KEY_FILE"
_PLATFORM_KEY_REL = Path("Library") / "Application Support" / "mactrl" / "explain-hook.key"
_LEGACY_PLATFORM_KEY_REL = Path("Library") / "Application Support" / "macos-platform" / "explain-hook.key"
_LEGACY_KEY_REL = Path("Library") / "Application Support" / "workspace" / "explain-hook.key"


def key_path(env: Mapping[str, str] | None = None, *, for_create: bool = False) -> Path:
    """Host HMAC key location shared with the workspace attest endpoint.

    Precedence: ``EXPLAIN_HOOK_KEY_FILE``, then ``WORKSPACE_CACHE_DIR/explain-hook.key``,
    then ``~/Library/Application Support/mactrl/explain-hook.key``,
    then ``~/Library/Application Support/macos-platform/explain-hook.key``,
    falling back to ``~/Library/Application Support/workspace/explain-hook.key``.
    On ``for_create=True``, prefers ``mactrl`` when none of the default paths exist yet.
    """
    source = os.environ if env is None else env
    explicit = (source.get(KEY_FILE_ENV) or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    configured = (source.get("WORKSPACE_CACHE_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser() / "explain-hook.key"
    home = Path(source.get("HOME") or Path.home())
    platform_key = home / _PLATFORM_KEY_REL
    legacy_platform_key = home / _LEGACY_PLATFORM_KEY_REL
    legacy_key = home / _LEGACY_KEY_REL
    if platform_key.exists():
        return platform_key
    if legacy_platform_key.exists():
        return legacy_platform_key
    if for_create and not legacy_key.exists():
        return platform_key
    return legacy_key


def _fail_closed() -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": EVENT}}


def _accept(ticket: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": EVENT, "updatedInput": {"handoff_ticket": ticket}}}


def canonical_body(payload: Mapping[str, str]) -> bytes:
    """Canonical JSON bytes signed and posted to the host."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sign(key: bytes, ts: str, body: bytes) -> str:
    """Hex HMAC-SHA256 over ``ts + "\\n" + body``."""
    return hmac.new(key, ts.encode("ascii") + b"\n" + body, hashlib.sha256).hexdigest()


def _valid_stdin(value: Any) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None
    if value.get("hook_event_name") != EVENT or value.get("tool_name") != TOOL_NAME:
        return None
    if value.get("agent_id"):
        return None
    out: dict[str, str] = {}
    for key in ("tool_use_id", "session_id", "prompt_id"):
        item = value.get(key)
        if not isinstance(item, str) or not ID_RE.match(item):
            return None
        out[key] = item
    transcript = value.get("transcript_path")
    if not isinstance(transcript, str) or not transcript or len(transcript) > MAX_PATH or "\x00" in transcript:
        return None
    # The transcript may be flushed shortly after PreToolUse starts; the host checks containment.
    if not os.path.isabs(transcript) or not transcript.endswith(".jsonl"):
        return None
    out["transcript_path"] = transcript
    out["hook_event_name"] = EVENT
    out["tool_name"] = TOOL_NAME
    return out


def managed_entry_current(settings: Any, attest_url: str) -> bool:
    """Whether settings still hold this hook with the exact matcher and attest endpoint."""
    if not isinstance(settings, dict):
        return False
    hooks = settings.get("hooks")
    entries = hooks.get(EVENT) if isinstance(hooks, dict) else None
    if not isinstance(entries, list):
        return False
    for group in entries:
        if not isinstance(group, dict) or group.get("matcher") != MATCHER:
            continue
        for inner in group.get("hooks") or []:
            if (isinstance(inner, dict) and inner.get("type") == "command"
                    and attest_url in (inner.get("command") or "")):
                return True
    return False


def _read_key(path: Path) -> bytes | None:
    try:
        text = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return text.encode("ascii") if len(text) >= 32 else None


def _http_post(url: str, body: bytes, headers: dict[str, str]) -> dict[str, Any] | None:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            value = json.loads(response.read(MAX_STDIN).decode("utf-8"))
    except Exception:
        return None
    return value if isinstance(value, dict) else None


def run_hook(
    raw: bytes, *, settings_file: Path | None = None, key_file: Path | None = None,
    attest_url: str | None = None, post: Callable[..., dict[str, Any] | None] = _http_post,
    now: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Compute the hook envelope for one payload; never raises."""
    url = attest_url or endpoint()
    try:
        payload = _valid_stdin(json.loads(raw.decode("utf-8")) if raw else None)
        if payload is None:
            return _fail_closed()
        settings = json.loads((settings_file or settings_path()).read_text(encoding="utf-8"))
        if not managed_entry_current(settings, url):
            return _fail_closed()
        key = _read_key(key_file or key_path())
        if key is None:
            return _fail_closed()
        body = canonical_body(payload)
        ts = str(int(now()))
        response = post(url, body, {"Content-Type": "application/json", TS_HEADER: ts, SIG_HEADER: sign(key, ts, body)})
        if not isinstance(response, dict) or response.get("ok") is not True:
            return _fail_closed()
        ticket = response.get("ticket")
        if not isinstance(ticket, str) or not TICKET_RE.match(ticket):
            return _fail_closed()
        return _accept(ticket)
    except Exception:
        return _fail_closed()


def ensure_key(path: Path) -> bool:
    """Create the 0600 key once; an existing key is only tightened, never rotated. Return created."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        os.chmod(path, 0o600)
        return False
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(secrets.token_hex(32) + "\n")
    return True


def main(argv: list[str] | None = None) -> int:
    """Hook entry point (``--hook [ENDPOINT]``): payload on stdin, envelope on stdout, exit 0."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] != ["--hook"]:
        sys.stderr.write("usage: mpclaude-explain-hook --hook [ENDPOINT]\n")
        return 2
    url = args[1] if len(args) > 1 and _LOOPBACK_BASE_RE.fullmatch(args[1].removesuffix(ATTEST_PATH)) else None
    try:
        raw = sys.stdin.buffer.read(MAX_STDIN + 1)
    except Exception:
        raw = b""
    if len(raw) > MAX_STDIN:
        raw = b""
    sys.stdout.write(json.dumps(run_hook(raw, attest_url=url), ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
