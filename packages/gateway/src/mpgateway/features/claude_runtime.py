"""Isolated live sampling and Bun AOT bytecode string extraction for Claude Code.

Claude Code >= 2.1.346 compiles its JavaScript bundle into Bun's ``BUNAOT01`` AOT
bytecode container instead of plain ES modules, so the vendored Acorn AST parser
finds zero JS modules. This module provides two complementary extraction paths:

1. ``sync_claude_runtime``: verifies the Apple code signature on the installed
   ``claude`` binary, pins a private copy, and executes two isolated loopback-only
   ``sandbox-exec`` runs to capture a deterministic, local-data-free first-turn
   ``/v1/messages`` wire snapshot (cached by binary SHA-256).
2. ``extract_bunaot_features``: parses the ``BUNAOT01`` string descriptor tables
   (``hdr+0xd0`` long/short entries and ``hdr+0xf8`` 8-byte string/atom entries)
   and string pool (``hdr+0xd8``), merging binary strings with live sampled
   protocol evidence to produce the canonical ``claude-code-features.json``
   feature and protocol catalog.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import suppress
import gzip
from http.server import BaseHTTPRequestHandler
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
from socketserver import TCPServer
import struct
import sys
import tempfile
from threading import Event, Thread
from time import monotonic
from typing import Any
import zlib

from mpcore.fs import sha256_hex
from mpcore.process import run_argv
from mpgateway_offload.claude_code_requests import ABSENT

_BUNAOT_MAGIC = b"BUNAOT01"
_LIMIT = 4 * 1024 * 1024
_TMP_ROOT = "/private/tmp"
_SANDBOX = "/usr/bin/sandbox-exec"
_SIGNER = (
    'anchor apple generic and identifier "com.anthropic.claude-code" '
    'and certificate leaf[subject.OU] = "Q6L2SF6YDW"'
)
_SAMPLE_MODEL = "claude-sonnet-4-6"
_ENV = {
    "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
    "SHELL": "/bin/zsh",
    "LANG": "en_US.UTF-8",
    "TERM": "dumb",
}
_INVALID = (LookupError, TypeError, ValueError, AttributeError, RecursionError)
_VERSION_RE = re.compile(r"\A\d+(?:\.\d+)+\Z")
_LOCAL_LEAK_RE = re.compile(
    r"/Users/|/private/|/tmp/|/var/folders/|127\.0\.0\.1:|"
    r"[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}",
    re.I,
)
_DATE_REMINDER_RE = re.compile(r"Today's date is \d{4}-\d{2}-\d{2}\.")
_OS_VERSION_RE = re.compile(r"(OS Version: )[^\r\n]+")
_BILLING_HASH_RE = re.compile(r"(x-anthropic-billing-header:[^\r\n]*\bcc_version=\d+(?:\.\d+)+)\.[0-9a-f]{3,8}\b")
_FIRST_SENTENCE_RE = re.compile(r"^([^\r\n]+?\.)(?=\s|$)")
_SUBAGENT_OPENER_RE = re.compile(
    r"^You are (?:an? [^\r\n.]{3,90}? for Claude Code(?:, Anthropic's official CLI for Claude)?|"
    r"the Claude guide agent)\."
)
_PEER_HEADER_PREFIX = "Another Claude session sent a message"
_PEER_TRAILER_PREFIXES = (
    "This came from another Claude session",
    "IMPORTANT: This is NOT from your user — it came from a different Claude session",
    'That "other Claude session" is an agent working inside this same session',
)
_PEER_SUFFIX_RESPONSE = " After completing your current task, decide whether/how to respond"
_PEER_SUFFIX_REPLY = _PEER_SUFFIX_RESPONSE + " (reply via SendMessage to the `from=` address)."
_PEER_SUFFIX_HOST = (
    " This message was delivered by your host application, and its `from=` is a host session id "
    "that SendMessage cannot reach: reply through the host's own messaging tool with that id, "
    "if it provides one."
)
_PEER_SHORT_TRAILER = (
    "This is from another Claude session, not your user. "
    "After completing your current task, decide whether/how to respond."
)

RuntimeSelection = tuple[dict[str, Any] | None, str | None]


class _SampleError(Exception):
    """A content-free Claude runtime sampling failure."""


def is_bunaot_binary(binary: Path | str) -> bool:
    """Return True when ``binary`` contains Bun's ``BUNAOT01`` AOT bytecode container."""
    path = Path(binary)
    if not path.is_file():
        return False
    overlap = len(_BUNAOT_MAGIC) - 1
    prev = b""
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(4 << 20), b""):
            if _BUNAOT_MAGIC in (prev + chunk):
                return True
            prev = chunk[-overlap:] if len(chunk) >= overlap else (prev + chunk)[-overlap:]
    return False


def _validate_sample(request: dict[str, Any]) -> str:
    if (
        set(request) != {"model", "system", "tools", "messages"}
        or not isinstance(request["model"], str)
        or not isinstance(request["system"], list)
        or not request["system"]
        or not isinstance(request["tools"], list)
        or not isinstance(request["messages"], list)
        or len(request["messages"]) != 1
    ):
        raise ValueError("invalid normalized Claude runtime sample")
    text = json.dumps(request, ensure_ascii=False, allow_nan=False)
    if len(text.encode("utf-8")) > _LIMIT or _LOCAL_LEAK_RE.search(text):
        raise ValueError("unexpected local data in Claude runtime sample")
    return text


def _scrub_local_text(text: str, *, home: str, home_slug: str, prompt: str) -> str:
    out = text.replace(home, "$SANDBOX_HOME").replace(home_slug, "$SANDBOX_HOME_SLUG")
    out = _DATE_REMINDER_RE.sub("Today's date is $DATE.", out)
    out = _OS_VERSION_RE.sub(r"\1$OS_VERSION", out)
    out = _BILLING_HASH_RE.sub(r"\1.$HASH", out)
    if out.strip() == prompt:
        return "$PROMPT"
    return out


def _normalize_sample(payload: bytes, home: str, key: str, prompt: str) -> dict[str, Any]:
    if payload.startswith(b"\x1f\x8b"):
        with gzip.open(io.BytesIO(payload)) as stream:
            payload = stream.read(_LIMIT + 1)
    if len(payload) > _LIMIT:
        raise ValueError("oversized Claude request")
    body = json.loads(payload)
    messages = body.get("messages")
    system = body.get("system")
    tools = body.get("tools")
    if (
        not isinstance(messages, list)
        or len(messages) != 1
        or not isinstance(system, list)
        or not system
        or not isinstance(tools, list)
    ):
        raise ValueError("expected one synthetic first turn")
    turn = messages[0]
    if not isinstance(turn, dict) or turn.get("role") != "user":
        raise ValueError("expected synthetic user turn")
    home_slug = home.replace("/", "-")

    def _clean_block(block: Any) -> Any:
        if isinstance(block, str):
            return _scrub_local_text(block, home=home, home_slug=home_slug, prompt=prompt)
        if not isinstance(block, dict):
            return block
        cleaned = dict(block)
        if isinstance(cleaned.get("text"), str):
            cleaned["text"] = _scrub_local_text(cleaned["text"], home=home, home_slug=home_slug, prompt=prompt)
        return cleaned

    clean_sys = [_clean_block(blk) for blk in system]
    content = turn.get("content")
    if isinstance(content, str):
        if prompt not in content:
            raise ValueError("missing synthetic prompt")
        clean_content: Any = _scrub_local_text(content, home=home, home_slug=home_slug, prompt=prompt)
    elif isinstance(content, list):
        if not any(isinstance(b, dict) and isinstance(b.get("text"), str) and prompt in b["text"] for b in content):
            raise ValueError("missing synthetic prompt")
        clean_content = [_clean_block(blk) for blk in content]
    else:
        raise ValueError("unexpected message content")

    request = {
        "model": str(body.get("model") or _SAMPLE_MODEL),
        "system": clean_sys,
        "tools": tools,
        "messages": [{"role": "user", "content": clean_content}],
    }
    text = _validate_sample(request)
    if any(marker in text for marker in (key, prompt, home, home_slug)):
        raise ValueError("synthetic input leaked into Claude runtime sample")
    return request


def _sse_reply(marker: str) -> bytes:
    events = (
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_probe",
                    "type": "message",
                    "role": "assistant",
                    "model": _SAMPLE_MODEL,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 0},
                },
            },
        ),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": marker}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 1}}),
        ("message_stop", {"type": "message_stop"}),
    )
    return "".join(f"event: {name}\ndata: {json.dumps(payload)}\n\n" for name, payload in events).encode("utf-8")


def _capture(binary: Path, prompt: str, deadline: float) -> dict[str, Any]:
    """Accept one authenticated synthetic turn and terminate cleanly with an SSE marker reply."""
    key, marker = secrets.token_hex(24), secrets.token_hex(12)
    samples: list[dict[str, Any] | None] = []
    active: socket.socket | None = None
    done = Event()

    class Receiver(BaseHTTPRequestHandler):
        timeout = 2

        def log_message(self, *args: Any) -> None:
            return  # Never log ephemeral credentials.

        def setup(self) -> None:
            nonlocal active
            super().setup()
            active = self.connection

        def finish(self) -> None:
            nonlocal active
            try:
                super().finish()
            finally:
                active = None

        def do_POST(self) -> None:
            if done.is_set():
                return
            auth_ok = (
                self.headers.get("Authorization") == f"Bearer {key}"
                or self.headers.get("x-api-key") == key
            )
            if self.path.partition("?")[0] != "/v1/messages" or not auth_ok:
                self.send_error(403)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= _LIMIT or samples:
                    raise ValueError
                payload = self.rfile.read(size)
                if len(payload) != size:
                    raise ValueError
                samples.append(_normalize_sample(payload, home, key, prompt))
            except (*_INVALID, OSError, EOFError, zlib.error):
                samples.append(None)
                self.send_error(400)
                return
            body = _sse_reply(marker)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with (
        tempfile.TemporaryDirectory(dir=_TMP_ROOT, prefix="claude-probe-") as home,
        TCPServer(("127.0.0.1", 0), Receiver) as server,
    ):
        work = Path(home) / "work"
        work.mkdir()
        port = server.server_address[1]
        env = dict(
            _ENV,
            HOME=home,
            TMPDIR=home,
            CLAUDE_CODE_TMPDIR=home,
            ANTHROPIC_BASE_URL=f"http://127.0.0.1:{port}",
            ANTHROPIC_AUTH_TOKEN=key,
            DISABLE_AUTOUPDATER="1",
            DISABLE_TELEMETRY="1",
            DISABLE_ERROR_REPORTING="1",
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
        )
        policy = (
            '(version 1)(deny default)(import "system.sb")(deny network*)'
            f'(allow process-exec file-map-executable (literal "{binary}"))'
            f'(allow file-read* (literal "{binary}") (literal "/bin/zsh") (literal "/private/etc/hosts"))'
            f'(allow file-read* file-write* (subpath "{home}"))'
            '(allow file-write* (literal "/dev/null"))'
            "(allow sysctl-read)"
            '(allow network-bind network-inbound (local ip "localhost:*"))'
            f'(allow network-outbound (remote ip "localhost:{port}"))'
        )
        server.timeout = 0.05

        def receive() -> None:
            while not done.is_set() and len(samples) < 2:
                server.handle_request()

        timeout = min(10.0, deadline - monotonic())
        if timeout <= 0.0:
            raise _SampleError("Claude runtime sampling timed out")
        worker = Thread(target=receive, daemon=True)
        worker.start()
        try:
            proc = run_argv(
                [
                    _SANDBOX, "-p", policy, str(binary), "-p",
                    "--no-session-persistence", "--model", _SAMPLE_MODEL, prompt,
                ],
                env=env,
                cwd=work,
                timeout=timeout,
                max_output_bytes=65536,
            )
        finally:
            done.set()
            if active is not None:
                with suppress(OSError):
                    active.shutdown(socket.SHUT_RDWR)
            worker.join(timeout=2.5)
        if proc.timed_out or worker.is_alive():
            raise _SampleError("Claude runtime sampling timed out")
        if len(samples) != 1 or samples[0] is None or marker.encode("utf-8") not in proc.stdout + proc.stderr:
            raise _SampleError("Claude binary did not send one valid first turn")
        return samples[0]


def sample_claude_runtime(binary: Path, digest: str) -> dict[str, Any]:
    """Pin an Apple-signed Claude binary and capture a deterministic normalized first-turn request."""
    deadline = monotonic() + 20.0
    with tempfile.TemporaryDirectory(dir=_TMP_ROOT, prefix="claude-bin-") as stage:
        pinned = Path(stage) / "claude"
        shutil.copyfile(binary, pinned)
        pinned.chmod(0o500)
        if sha256_hex(pinned.read_bytes()) != digest:
            raise _SampleError("Claude binary changed during extraction")
        verify = run_argv(
            [
                _SANDBOX, "-p", "(version 1)(allow default)(deny network*)",
                "/usr/bin/codesign", "--verify", "--strict", f"-R={_SIGNER}", str(pinned),
            ],
            env=dict(_ENV, HOME=stage, TMPDIR=stage),
            cwd=stage,
            timeout=5,
        )
        if verify.returncode != 0:
            raise _SampleError("Claude binary signature verification failed")
        first = _capture(pinned, "Return the word OK.", deadline)
        repeat = _capture(pinned, "Respond with READY.", deadline)
        if json.dumps(first, sort_keys=True) != json.dumps(repeat, sort_keys=True):
            raise _SampleError("inconsistent Claude runtime samples")
        return first


def _validate_runtime_record(record: Any) -> dict[str, Any] | None:
    try:
        if (
            not isinstance(record, Mapping)
            or set(record) != {"version", "sha256", "sample"}
            or not isinstance(record["version"], str)
            or not _VERSION_RE.fullmatch(record["version"])
            or not re.fullmatch(r"[0-9a-f]{64}", str(record["sha256"]))
            or not isinstance(record["sample"], dict)
        ):
            return None
        _validate_sample(record["sample"])
        return {"version": record["version"], "sha256": record["sha256"], "sample": record["sample"]}
    except _INVALID:
        return None


def sync_claude_runtime(
    client: Mapping[str, Any],
    previous: Any,
    *,
    check: bool,
) -> RuntimeSelection:
    """Refresh the cached live Claude first-turn sample on SHA miss, preserving last-good on error."""
    old = _validate_runtime_record(previous)
    version = client.get("version")
    digest = client.get("sha256")
    raw_path = client.get("path")
    if (
        sys.platform != "darwin"
        or not isinstance(raw_path, str)
        or not isinstance(version, str)
        or not _VERSION_RE.fullmatch(version)
        or not isinstance(digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
    ):
        return old, None
    binary = Path(raw_path)
    try:
        stamp = binary.stat()
        if binary.resolve(strict=True) != binary or not binary.is_file() or not os.access(binary, os.X_OK):
            return old, None
        if old and old["sha256"] == digest:
            return {**old, "version": version}, None
        if check:
            return old, "claude_runtime_sampling_pending"
        sample = sample_claude_runtime(binary, digest)
        current = binary.stat()
        if not os.path.samestat(stamp, current) or stamp.st_ctime_ns != current.st_ctime_ns:
            raise _SampleError("Claude binary changed during sampling")
        return {"version": version, "sha256": digest, "sample": sample}, None
    except (*_INVALID, OSError, RuntimeError, _SampleError) as exc:
        reason = str(exc) if isinstance(exc, _SampleError) else f"Claude sampling failed ({type(exc).__name__})"
        return old, reason


# ── BUNAOT01 String Table & Pool Extraction ─────────────────────────────────

def _decode_pool_entry(pool: bytes, off: int, length: int, *, force_u16: bool | None = None) -> str | None:
    if length <= 0 or off < 0 or off >= len(pool):
        return None
    use_u16 = force_u16
    if use_u16 is None and length >= 2 and off + length * 2 <= len(pool):
        sample = pool[off : off + min(length, 32) * 2]
        odd_zero = sum(1 for i in range(1, len(sample), 2) if sample[i] == 0)
        even_zero = sum(1 for i in range(0, len(sample), 2) if sample[i] == 0)
        use_u16 = odd_zero >= len(sample) // 4 and even_zero == 0
    if use_u16:
        if off + length * 2 > len(pool):
            return None
        try:
            return pool[off : off + length * 2].decode("utf-16le", "strict")
        except UnicodeDecodeError:
            return None
    if off + length > len(pool):
        return None
    try:
        return pool[off : off + length].decode("utf-8", "strict")
    except UnicodeDecodeError:
        return None


def read_bunaot_strings(binary: Path | str) -> tuple[list[str], bytes]:
    """Decode all indexed string literals and return ``(strings, raw_pool)`` from a ``BUNAOT01`` binary."""
    data = Path(binary).read_bytes()
    aot = data.find(_BUNAOT_MAGIC)
    if aot < 0 or aot + 0x100 > len(data):
        raise ValueError("bunaot_header_absent")
    d0_off, d0_len = struct.unpack_from("<II", data, aot + 0xD0)
    d8_off, d8_len = struct.unpack_from("<II", data, aot + 0xD8)
    f8_off, f8_len = struct.unpack_from("<II", data, aot + 0xF8)
    if (
        d8_len == 0
        or aot + d8_off + d8_len > len(data)
        or aot + d0_off + d0_len > len(data)
        or aot + f8_off + f8_len > len(data)
    ):
        raise ValueError("bunaot_section_bounds_invalid")
    d0 = data[aot + d0_off : aot + d0_off + d0_len]
    f8 = data[aot + f8_off : aot + f8_off + f8_len]
    pool = data[aot + d8_off : aot + d8_off + d8_len]

    strings: list[str] = []
    seen: set[str] = set()

    def _add(value: str | None) -> None:
        if value is not None and value not in seen:
            seen.add(value)
            strings.append(value)

    # 8-byte atom/constant table (hdr+0xf8): (packed (off<<8)|len, (flags<<24)|hash). Bit 0 of flags is UTF-16LE.
    for pos in range(0, len(f8) - 7, 8):
        packed, meta = struct.unpack_from("<II", f8, pos)
        if packed == 0:
            continue
        is_u16 = bool((meta >> 24) & 1)
        _add(_decode_pool_entry(pool, packed >> 8, packed & 0xFF, force_u16=is_u16))

    # Variable table (hdr+0xd0): 16-byte long records (0, off, len, hash) + 4-byte short records (off<<8)|len.
    pos = 0
    end_d0 = len(d0)
    while pos + 4 <= end_d0:
        word = struct.unpack_from("<I", d0, pos)[0]
        if word == 0 and pos + 16 <= end_d0:
            off, length, _ = struct.unpack_from("<3I", d0, pos + 4)
            if 0 < off < len(pool) and 1 <= length <= 500_000:
                val = _decode_pool_entry(pool, off, length)
                if val is not None:
                    _add(val)
                    pos += 16
                    continue
        _add(_decode_pool_entry(pool, word >> 8, word & 0xFF))
        pos += 4

    return strings, pool


def _pool_contains(pool: bytes, text: str) -> bool:
    return text.encode("utf-8") in pool or text.encode("utf-16le") in pool


def _first_sentence(text: str) -> str | None:
    first_line = text.lstrip().splitlines()[0].strip() if text.strip() else ""
    if not first_line:
        return None
    match = _FIRST_SENTENCE_RE.match(first_line)
    return match.group(1).strip() if match else None


def _pick_single_by_prefix(strings: list[str], prefix: str, *, min_chars: int = 1) -> str | None:
    hits = [s.strip() for s in strings if s.strip().startswith(prefix) and len(s.strip()) >= min_chars]
    if not hits:
        return None
    # Deduplicate identical stripped strings; prefer the canonical full prompt when one exists.
    uniq = list(dict.fromkeys(hits))
    if len(uniq) == 1:
        return uniq[0]
    return max(uniq, key=len)


def _runtime_reminder_blocks(runtime_sample: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(runtime_sample, Mapping):
        return []
    messages = runtime_sample.get("messages")
    if not isinstance(messages, list) or not messages:
        return []
    content = messages[0].get("content") if isinstance(messages[0], Mapping) else None
    if not isinstance(content, list):
        return []
    out: list[str] = []
    for blk in content:
        if isinstance(blk, Mapping) and isinstance(blk.get("text"), str):
            out.append(blk["text"])
    return out


def _runtime_system_texts(runtime_sample: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(runtime_sample, Mapping):
        return []
    system = runtime_sample.get("system")
    if not isinstance(system, list):
        return []
    return [blk["text"] for blk in system if isinstance(blk, Mapping) and isinstance(blk.get("text"), str)]


def _extract_peer_wrappers(strings: list[str], pool: bytes) -> dict[str, Any] | None:
    headers = [
        candidate
        for candidate in (
            _PEER_HEADER_PREFIX,
            f"{_PEER_HEADER_PREFIX}:",
            f"{_PEER_HEADER_PREFIX} while you were working:",
        )
        if _pool_contains(pool, candidate)
    ]
    trailers: list[str] = []
    seen: set[str] = set()

    def _push(val: str) -> None:
        cleaned = val.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            trailers.append(cleaned)

    has_response = _pool_contains(pool, _PEER_SUFFIX_RESPONSE)
    has_reply = _pool_contains(pool, _PEER_SUFFIX_REPLY)
    has_host = _pool_contains(pool, _PEER_SUFFIX_HOST)

    for prefix in _PEER_TRAILER_PREFIXES:
        base = _pick_single_by_prefix(strings, prefix, min_chars=200)
        if not base:
            continue
        if prefix.startswith("IMPORTANT:"):
            if has_reply:
                _push(base + _PEER_SUFFIX_REPLY)
            _push(base)
        else:
            if has_reply:
                _push(base + _PEER_SUFFIX_REPLY)
            _push(base)
            if has_response:
                _push(base + _PEER_SUFFIX_RESPONSE + ".")
            if has_response and has_host:
                _push(base + _PEER_SUFFIX_RESPONSE + "." + _PEER_SUFFIX_HOST)
            if has_host:
                _push(base + _PEER_SUFFIX_HOST)

    if _pool_contains(pool, _PEER_SHORT_TRAILER):
        _push(_PEER_SHORT_TRAILER)

    # Mid-turn user and plugin queued-text trailers.
    user_midturn = _pick_single_by_prefix(strings, "This is how Claude Code surfaces messages the user sends mid-turn", min_chars=80)
    if user_midturn:
        _push(user_midturn)
    for prefix, tail_anchor, full in (
        (
            "This is how Claude Code surfaces prompts a plugin submits mid-turn",
            "Address the message above as you continue this turn.",
            "This is how Claude Code surfaces prompts a plugin submits mid-turn — within the running turn, "
            "often alongside the next tool result. Address the message above as you continue this turn.",
        ),
        (
            "This is how Claude Code surfaces a prompt a plugin submits between",
            "Address the message above.",
            "This is how Claude Code surfaces a prompt a plugin submits between turns — "
            "it starts this turn in the user's place. Address the message above.",
        ),
    ):
        if _pool_contains(pool, prefix) and _pool_contains(pool, tail_anchor):
            _push(full)

    if not headers or not trailers:
        return None
    return {
        "match": "exact_set",
        "text": headers[0],
        "texts": [*headers, *trailers],
        "headers": headers,
        "trailers": trailers,
        "occurrences": len(headers) + len(trailers),
    }


def _extract_runtime_listings(
    strings: list[str],
    pool: bytes,
    runtime_sample: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    agent_headers: list[str] = []
    deferred_headers: list[str] = []
    skill_headers: list[str] = []
    agent_guides: list[dict[str, str]] = []

    def _add_unique(target: list[str], value: str) -> None:
        cleaned = value.strip()
        if cleaned and cleaned not in target:
            target.append(cleaned)

    # 1. Harvest exact live runtime listing headers from the sampled first turn.
    for blk in _runtime_reminder_blocks(runtime_sample):
        inner = re.sub(r"\A\s*<system-reminder>\s*|\s*</system-reminder>\s*\Z", "", blk, flags=re.I)
        first_line = inner.splitlines()[0].strip() if inner.splitlines() else ""
        if first_line.startswith(("Available agent types for the Agent tool:", "New agent types are now available for the Agent tool:")):
            _add_unique(agent_headers, first_line)
        elif first_line.startswith(("The following deferred tools are ", "The following tools were loaded earlier")):
            _add_unique(deferred_headers, first_line)
        elif first_line.startswith("The following skills are "):
            _add_unique(skill_headers, first_line)

    # 2. Verify all additional template variants from the BUNAOT01 string tables & pool.
    for hdr in (
        "Available agent types for the Agent tool:",
        "New agent types are now available for the Agent tool:",
    ):
        if _pool_contains(pool, hdr):
            _add_unique(agent_headers, hdr)

    deferred_templates = (
        (
            "The following deferred tools are now available via ",
            ". Their schemas are NOT loaded — calling them directly will fail with InputValidationError. Use ",
            'The following deferred tools are now available via ToolSearch. Their schemas are NOT loaded — '
            'calling them directly will fail with InputValidationError. Use ToolSearch with query '
            '"select:<name>[,<name>...]" to load tool schemas before calling them:',
        ),
        (
            "The following deferred tools are available via ",
            "to load tool schemas before calling them:",
            'The following deferred tools are available via ToolSearch. Their schemas are NOT loaded. '
            'Use ToolSearch with query "select:<name>[,<name>...]" to load tool schemas before calling them:',
        ),
        (
            "The following deferred tools are available via ",
            "This list is shortened to save room: a row such as mcp__claude_ai_Slack__*",
            "The following deferred tools are available via ToolSearch. Their schemas are NOT loaded. "
            "This list is shortened to save room: a row such as mcp__claude_ai_Slack__* (42) stands for "
            "42 tools of that server, and their names are not shown. This list does not show all that you can do. "
            "Before you answer from memory, or say that a thing does not exist or cannot be done, on a matter "
            'that such a server may cover, search that server\'s tools. To search, use ToolSearch with a word '
            'of the server\'s name that other servers do not share, after a +, and then words for what you need, '
            'such as query "+slack send message". Query "mcp__claude_ai_Slack__" alone gives that server\'s first '
            'tools. A query cannot hold the *. For a tool whose full name you know, use query '
            '"select:<name>[,<name>...]". Load a tool\'s schema before you call it. The tools are:',
        ),
        (
            "The following tools were loaded earlier in this conversation, but their schemas are no longer in your context.",
            "Load only the tools that you need. The tools are:",
            "The following tools were loaded earlier in this conversation, but their schemas are no longer in your context. "
            "A call without the schema can have wrong or missing input. Before you call one of them, use ToolSearch with "
            'query "select:<name>[,<name>...]" to load its schema. Load only the tools that you need. The tools are:',
        ),
    )
    for part_a, part_b, full in deferred_templates:
        if _pool_contains(pool, part_a) and _pool_contains(pool, part_b):
            _add_unique(deferred_headers, full)

    skill_templates = (
        (
            "The following skills are available for use with the Skill tool",
            "The following skills are available for use with the Skill tool",
            "The following skills are available for use with the Skill tool:",
        ),
        (
            "The following skills are available for use with the Skill tool",
            "This list adds to the skills listed earlier in this conversation and is not the full list",
            "The following skills are also available for use with the Skill tool. "
            "This list adds to the skills listed earlier in this conversation and is not the full list:",
        ),
        (
            'available; a script loads one with `await tools.Skill({skill: "name"})`',
            "right after the script's result",
            'The following skills are available; a script loads one with `await tools.Skill({skill: "name"})`, '
            "and its instructions arrive as a message right after the script's result:",
        ),
        (
            'available; a script loads one with `await tools.Skill({skill: "name"})`',
            "This list adds to the skills listed earlier in this conversation and is not the full list",
            'The following skills are also available; a script loads one with `await tools.Skill({skill: "name"})`, '
            "and its instructions arrive as a message right after the script's result. "
            "This list adds to the skills listed earlier in this conversation and is not the full list:",
        ),
    )
    for part_a, part_b, full in skill_templates:
        if _pool_contains(pool, part_a) and _pool_contains(pool, part_b):
            _add_unique(skill_headers, full)

    # Built-in brand-mentioning agent guides from string table + pool.
    guide_specs = (
        ("claude-code-guide", "Answer questions about Claude Code itself:"),
        ("statusline-setup", "Use this agent to configure the user's Claude Code status line setting."),
    )
    for guide_name, desc_prefix in guide_specs:
        desc = _pick_single_by_prefix(strings, desc_prefix, min_chars=30)
        if not desc and _pool_contains(pool, guide_name) and _pool_contains(pool, desc_prefix):
            desc = desc_prefix
        if desc and _pool_contains(pool, guide_name):
            agent_guides.append({"name": guide_name, "description": desc})

    if not (agent_headers and deferred_headers and skill_headers):
        return None
    return {
        "match": "exact_set",
        "text": agent_headers[0],
        "texts": [*agent_headers, *deferred_headers, *skill_headers],
        "agent_headers": agent_headers,
        "deferred_headers": deferred_headers,
        "skill_headers": skill_headers,
        "agent_guides": agent_guides,
        "occurrences": len(agent_headers) + len(deferred_headers) + len(skill_headers) + len(agent_guides),
    }


def extract_bunaot_features(
    binary: Path | str,
    *,
    rules: Mapping[str, Mapping[str, Any]],
    runtime_sample: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract Claude Code features and protocol definitions from a ``BUNAOT01`` binary."""
    strings, pool = read_bunaot_strings(binary)
    features: dict[str, Any] = {}
    failed: dict[str, str] = {}

    def _record(name: str, spec: dict[str, Any] | None, failure: str = ABSENT) -> None:
        if name not in rules:
            return
        if spec is None:
            failed[name] = failure
        else:
            features[name] = {**spec, "anchor": rules[name]["anchor"], "rule": rules[name]["rule"]}

    # 1. Exact prompt constants from the BUNAOT01 indexed string tables.
    exact_specs = (
        ("recap", "The user stepped away and is coming back."),
        ("narration", "You are narrating"),
        ("rename", "Generate a short kebab-case name (2-4 words)"),
        ("session_title", "You are naming a coding session so the user can pick it out"),
        ("tool_use_summary", "Write a short summary of what was done in this turn"),
        ("prompt_suggestion", "[SUGGESTION MODE: Suggest what the user might naturally type next"),
        ("instructions_header", "Codebase and user instructions are shown below."),
    )
    for name, prefix in exact_specs:
        if name not in rules:
            continue
        min_chars = int(rules[name].get("min_chars") or 1)
        text = _pick_single_by_prefix(strings, prefix, min_chars=min_chars)
        if text is None and name == "tool_use_summary":
            text = _pick_single_by_prefix(strings, "Write a short", min_chars=min_chars)
            if text and "tool" not in text.lower() and "summary" not in text.lower():
                text = None
        _record(name, {"match": "exact", "text": text, "occurrences": 1} if text else None)

    # 2. agent_summary (contains_all with opening head + Good/Bad examples tail).
    if "agent_summary" in rules:
        head = "most recent action in 3-5 words using present tense (-ing). Name the file or function, not the branch."
        tail = _pick_single_by_prefix(strings, 'Good: "Reading runAgent.ts"', min_chars=120)
        if _pool_contains(pool, head) and tail:
            _record("agent_summary", {"match": "contains_all", "text": head, "requires": [head, tail], "occurrences": 1})
        else:
            _record("agent_summary", None)

    # 3. monitor_event (contains_all with <task-notification> and </event>).
    if "monitor_event" in rules:
        mon_text = 'Monitor event: "'
        if _pool_contains(pool, mon_text) and _pool_contains(pool, "<task-notification>") and _pool_contains(pool, "</event>"):
            _record(
                "monitor_event",
                {"match": "contains_all", "text": mon_text, "requires": ["<task-notification>", "</event>"], "occurrences": 1},
            )
        else:
            _record("monitor_event", None)

    # 4. auto_mode (system_prefix from long security-monitor policy template).
    if "auto_mode" in rules:
        prefix_chars = int(rules["auto_mode"].get("prefix_chars") or 240)
        policy = _pick_single_by_prefix(strings, "You are a security monitor for autonomous AI coding agents.", min_chars=4000)
        if policy and _pool_contains(pool, "<transcript>") and _pool_contains(pool, "</transcript>"):
            _record(
                "auto_mode",
                {"match": "system_prefix", "text": policy[:prefix_chars], "occurrences": 1},
            )
        else:
            _record("auto_mode", None)

    # 5. injected_context (<system-reminder>...</system-reminder>), verified via live sample and/or pool.
    if "injected_context" in rules:
        live_ok = any(
            blk.lstrip().startswith("<system-reminder>") and blk.rstrip().endswith("</system-reminder>")
            for blk in _runtime_reminder_blocks(runtime_sample)
        )
        pool_ok = _pool_contains(pool, "<system-reminder>") and _pool_contains(pool, "</system-reminder>")
        if live_ok or pool_ok:
            _record(
                "injected_context",
                {
                    "match": "wraps_whole_text",
                    "text": "<system-reminder>...</system-reminder>",
                    "requires": ["<system-reminder>", "</system-reminder>"],
                    "occurrences": 1,
                },
            )
        else:
            _record("injected_context", None)

    # 6. cli_prefixes (exact_set from f8/d0 + live runtime system opener).
    if "cli_prefixes" in rules:
        cli_texts: list[str] = []
        cli_seen: set[str] = set()
        for s in strings:
            cleaned = s.strip()
            if (
                cleaned
                and cleaned not in cli_seen
                and "\n" not in cleaned
                and len(cleaned) <= 140
                and (
                    cleaned.startswith("You are Claude Code, Anthropic's official CLI for Claude")
                    or cleaned.startswith("You are a Claude agent, built on Anthropic's Claude Agent SDK")
                )
            ):
                cli_seen.add(cleaned)
                cli_texts.append(cleaned)
        for sys_blk in _runtime_system_texts(runtime_sample):
            first = sys_blk.strip()
            if first and "\n" not in first and ("Claude" in first or "Anthropic" in first) and first not in cli_seen:
                cli_seen.add(first)
                cli_texts.append(first)
        min_count = int(rules["cli_prefixes"].get("min_count") or 2)
        if len(cli_texts) >= min_count:
            _record(
                "cli_prefixes",
                {"match": "exact_set", "text": cli_texts[0], "texts": cli_texts, "occurrences": len(cli_texts)},
            )
        else:
            _record("cli_prefixes", None)

    # 7. subagent_prompts (prefix_list of built-in brand-mentioning subagent openers).
    if "subagent_prompts" in rules:
        sub_texts: list[str] = []
        sub_seen: set[str] = set()
        for s in strings:
            opener = _first_sentence(s)
            if opener and _SUBAGENT_OPENER_RE.match(opener) and opener not in sub_seen:
                sub_seen.add(opener)
                sub_texts.append(opener)
        if sub_texts:
            _record(
                "subagent_prompts",
                {"match": "prefix_list", "text": sub_texts[0], "texts": sub_texts, "occurrences": len(sub_texts)},
            )
        else:
            _record("subagent_prompts", None)

    # 8. environment_bullets (prefix_list from string table + live # Environment bullets).
    if "environment_bullets" in rules:
        env_texts: list[str] = []
        env_seen: set[str] = set()
        for prefix in (
            "The most recent Claude models are the Claude ",
            "Claude Code is available as a CLI in the terminal",
            "Fast mode for Claude Code gives faster output",
        ):
            found = _pick_single_by_prefix(strings, prefix, min_chars=20)
            if found and found not in env_seen:
                env_seen.add(found)
                env_texts.append(found)
        # Also include any brand-mentioning `# Environment` bullets observed in the live runtime sample.
        for sys_blk in _runtime_system_texts(runtime_sample):
            env_m = re.search(r"(?m)^# Environment\s*\n([\s\S]*?)(?:\n# |\Z)", sys_blk)
            if not env_m:
                continue
            for line in env_m.group(1).splitlines():
                stripped = re.sub(r"^[ \t]*-[ \t]+", "", line).strip()
                if (
                    len(stripped) >= 20
                    and re.search(r"\b(?:Claude|Anthropic)\b", stripped)
                    and not any(stripped.startswith(existing) for existing in env_texts)
                ):
                    env_seen.add(stripped)
                    env_texts.append(stripped)
        min_count = int(rules["environment_bullets"].get("min_count") or 2)
        if len(env_texts) >= min_count:
            _record(
                "environment_bullets",
                {"match": "prefix_list", "text": env_texts[0], "texts": env_texts, "occurrences": len(env_texts)},
            )
        else:
            _record("environment_bullets", None)

    # 9. peer_wrappers & runtime_listings.
    if "peer_wrappers" in rules:
        _record("peer_wrappers", _extract_peer_wrappers(strings, pool))
    if "runtime_listings" in rules:
        _record("runtime_listings", _extract_runtime_listings(strings, pool, runtime_sample))

    return {"features": features, "failed": failed}
