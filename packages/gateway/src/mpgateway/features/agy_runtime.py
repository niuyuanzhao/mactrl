"""Sample the signed Homebrew Antigravity CLI against a disposable loopback gateway."""

from __future__ import annotations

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
import sys
import tempfile
from threading import Event, Thread
from time import monotonic
from typing import Any
from uuid import UUID
import zlib

from mpcore.fs import sha256_hex
from mpcore.process import run_argv

from .agy import DEFAULT_CLI_CASKROOM

CLI_MODELS: dict[str, str] = {
    "gemini": "gemini-3-pro",
    "claude": "claude-opus-4-6-thinking",
}
_LIMIT = 4 * 1024 * 1024
_TMP_ROOT = "/private/tmp"
_SANDBOX = "/usr/bin/sandbox-exec"
_SIGNER = 'anchor apple generic and identifier "cli" and certificate leaf[subject.OU] = "EQHXZ8M8AV"'
_ENV = {
    "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
    "SHELL": "/bin/zsh",
    "LANG": "en_US.UTF-8",
    "TERM": "dumb",
}
_INVALID = (LookupError, TypeError, ValueError, AttributeError, RecursionError)
_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)+(?:,[0-9]+)?")
RuntimeSelection = tuple[dict[str, Any] | None, dict[str, str]]


class _SampleError(Exception):
    """A content-free sampling failure."""


def _validate(request: dict[str, Any]) -> str:
    (part,) = request["systemInstruction"]["parts"]
    system = part["text"]
    if (
        set(request) != {"contents", "systemInstruction", "tools"}
        or set(part) != {"text"}
        or set(request["systemInstruction"]) != {"parts"}
        or not isinstance(request["tools"], list)
        or request["contents"] != []
        or "$SANDBOX_HOME/work" not in system
        or re.findall(r"^Conversation ID: (.*)$", system, re.M) != ["$SESSION_ID"]
    ):
        raise ValueError("invalid normalized CLI workspace")
    text = json.dumps(request, ensure_ascii=False, allow_nan=False)
    if len(text.encode()) > _LIMIT or re.search(
        r"/Users/|/private/|/tmp/|/var/folders/|127\.0\.0\.1:|[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}",
        text,
        re.I,
    ):
        raise ValueError("unexpected local data in CLI profile")
    return text


def _normalize(payload: bytes, home: str, key: str, prompt: str) -> dict[str, Any]:
    if payload.startswith(b"\x1f\x8b"):
        with gzip.open(io.BytesIO(payload)) as stream:
            payload = stream.read(_LIMIT + 1)
    if len(payload) > _LIMIT:
        raise ValueError("oversized CLI request")
    body = json.loads(payload)
    (turn,) = body["contents"]
    (part,) = turn["parts"]
    if turn["role"] != "user" or set(part) != {"text"} or prompt not in part["text"]:
        raise ValueError("expected one synthetic turn")
    (part,) = body["systemInstruction"]["parts"]
    system = part["text"]
    (cid,) = re.findall(r"^Conversation ID: ([0-9a-f-]{36})$", system, re.M)
    if str(UUID(cid)) != cid or f"{home}/work" not in system:
        raise ValueError("unknown CLI session")
    part["text"] = system.replace(home, "$SANDBOX_HOME").replace(cid, "$SESSION_ID")
    request = {"systemInstruction": {"parts": [part]}, "tools": body["tools"], "contents": []}
    text = _validate(request)
    if any(marker in text for marker in (key, prompt, home, cid)):
        raise ValueError("synthetic input in CLI profile")
    return request


def _capture(binary: Path, model: str, prompt: str, deadline: float) -> dict[str, Any]:
    """Accept one authenticated synthetic turn and make the CLI acknowledge a terminal error."""
    key, marker = secrets.token_hex(24), secrets.token_hex(16)
    samples: list[dict[str, Any] | None] = []
    active, done = None, Event()

    class Receiver(BaseHTTPRequestHandler):
        timeout = 2

        def log_message(self, *args):
            return  # Do not log the ephemeral gateway key.

        def handle(self):
            nonlocal active
            active = self.connection
            try:
                if not done.is_set():
                    super().handle()
            except OSError:
                samples.append(None)
            finally:
                active = None

        def do_POST(self):
            if (
                self.path.partition("?")[0] != f"/v1beta/models/{model}:streamGenerateContent"
                or self.headers.get("Authorization") != f"Bearer {key}"
            ):
                self.send_error(403)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= _LIMIT or samples:
                    raise ValueError
                payload = self.rfile.read(size)
                if len(payload) != size:
                    raise ValueError
                samples.append(_normalize(payload, home, key, prompt))
            except (*_INVALID, OSError, EOFError, zlib.error):
                samples.append(None)
                self.send_error(400)
                return
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps({"error": {"code": 400, "message": marker, "status": "INVALID_ARGUMENT"}}).encode()
            )

    with tempfile.TemporaryDirectory(dir=_TMP_ROOT, prefix="agy-probe-") as home, \
            TCPServer(("127.0.0.1", 0), Receiver) as server:
        work = Path(home) / "work"
        work.mkdir()
        port = server.server_address[1]
        env = dict(
            _ENV,
            HOME=home,
            TMPDIR=home,
            AGY_CLI_DISABLE_AUTO_UPDATE="true",
            AGY_LLM_GATEWAY_URL=f"http://127.0.0.1:{port}",
            AGY_LLM_GATEWAY_MODELS=model,
            AGY_LLM_GATEWAY_API_KEY=key,
        )
        policy = f"""(version 1)(deny default)(import "system.sb")(deny network*)
            (allow process-exec file-map-executable (literal "{binary}"))
            (allow file-read* (literal "{binary}") (literal "/bin/zsh") (literal "/private/etc/hosts"))
            (allow file-read* file-write* (subpath "{home}"))
            (allow file-write* (literal "/dev/null"))
            (allow sysctl-read)
            (allow network-bind network-inbound (local ip "localhost:*"))
            (allow network-outbound (remote ip "localhost:{port}"))"""
        server.timeout = 0.05

        def receive():
            while not done.is_set() and len(samples) < 2:
                server.handle_request()

        timeout = min(12, deadline - monotonic())
        if timeout <= 0.0:
            raise _SampleError("CLI sampling timed out")
        worker = Thread(target=receive, daemon=True)
        worker.start()
        try:
            proc = run_argv(
                [
                    _SANDBOX, "-p", policy, str(binary), "--model", model,
                    "--print-timeout", "6s", "--disable-slash-commands", "-p", prompt,
                ],
                env=env,
                cwd=work,
                timeout=timeout,
                max_output_bytes=65536,
            )
        finally:
            done.set()
            # Interrupt even a peer trickling partial headers inside the socket timeout.
            if (connection := active) is not None:
                with suppress(OSError):
                    connection.shutdown(socket.SHUT_RDWR)
            worker.join(timeout=2.5)
        if proc.timed_out or worker.is_alive():
            raise _SampleError("CLI sampling timed out")
        if len(samples) != 1 or samples[0] is None or marker.encode() not in proc.stderr + proc.stdout:
            raise _SampleError("CLI did not send one valid first turn")
        return samples[0]


def _sample(binary: Path, digest: str) -> dict[str, Any]:
    """Pin verified bytes in a private directory across the four isolated launches."""
    deadline = monotonic() + 20
    with tempfile.TemporaryDirectory(dir=_TMP_ROOT, prefix="agy-cli-") as stage:
        pinned = Path(stage) / "antigravity"
        shutil.copyfile(binary, pinned)
        pinned.chmod(0o500)
        if sha256_hex(pinned.read_bytes()) != digest:
            raise _SampleError("CLI changed during extraction")
        result = run_argv(
            [
                _SANDBOX, "-p", "(version 1)(allow default)(deny network*)",
                "/usr/bin/codesign", "--verify", "--strict", f"-R={_SIGNER}", str(pinned),
            ],
            env=dict(_ENV, HOME=stage, TMPDIR=stage),
            cwd=stage,
            timeout=5,
        )
        if result.returncode != 0:
            raise _SampleError("CLI signature verification failed")
        profiles: dict[str, Any] = {}
        for family, model in CLI_MODELS.items():
            first = _capture(pinned, model, "Return the word OK.", deadline)
            repeat = _capture(pinned, model, "Respond with READY.", deadline)
            if json.dumps(first, sort_keys=True) != json.dumps(repeat, sort_keys=True):
                raise _SampleError("inconsistent CLI samples")
            profiles[family] = first
        return profiles


def select_cli_runtime(previous: Any, candidate: Any) -> RuntimeSelection:
    """Promote a newly sampled dual-family CLI snapshot only when both core contracts pass."""
    from mpgateway_harness.cli_codec import CLI_CORE_TOOLS, check_cli_profile_drift
    from mpgateway_harness.cli_system import extract_cli_skeleton

    try:
        profiles = candidate["profiles"]
        if (
            set(candidate) != {"version", "profiles", "sha256"}
            or not _VERSION.fullmatch(candidate["version"])
            or not re.fullmatch("[a-f0-9]{64}", candidate["sha256"])
            or profiles.keys() != CLI_MODELS.keys()
        ):
            raise ValueError
        drift: dict[str, str] = {}
        for family, request in profiles.items():
            _validate(request)
            if not extract_cli_skeleton(request["systemInstruction"]["parts"][0]["text"], set(), False):
                raise _SampleError(f"{family}: invalid CLI instruction skeleton")
            drift.update({f"{family}.{name}": reason for name, reason in check_cli_profile_drift(request).items()})
        if not any(key.partition(".")[2] in CLI_CORE_TOOLS for key in drift):
            return candidate, drift
    except (*_INVALID, _SampleError) as exc:
        drift = {"sampling": str(exc) if isinstance(exc, _SampleError) else "invalid CLI runtime evidence"}
    return (select_cli_runtime(None, previous)[0] if previous else None), drift


def sync_cli_runtime(cli: dict[str, Any], previous: Any, *, check: bool) -> RuntimeSelection:
    """Refresh sampled CLI profiles on binary SHA miss while preserving last-good evidence on drift."""
    old, drift = select_cli_runtime(None, previous) if previous else (None, {})
    version, digest = cli.get("version"), cli.get("sha256")
    try:
        if (
            sys.platform != "darwin"
            or not cli.get("present")
            or not _VERSION.fullmatch(version or "")
            or cli.get("path") != str(DEFAULT_CLI_CASKROOM / version / "antigravity")
        ):
            return old, {"sampling": "canonical CLI unavailable"} if previous else {}
        binary = Path(cli["path"])
        stamp = binary.stat()
        if binary.resolve(strict=True) != binary or not binary.is_file() or not os.access(binary, os.X_OK):
            raise _SampleError("unexpected CLI installation")
        if old and old["sha256"] == digest:
            return {**old, "version": version}, drift
        if check:
            raise _SampleError("CLI sampling pending")
        profiles = _sample(binary, digest)
        current = binary.stat()
        if not os.path.samestat(stamp, current) or stamp.st_ctime_ns != current.st_ctime_ns:
            raise _SampleError("CLI changed during sampling")
        return select_cli_runtime(old, {"version": version, "sha256": digest, "profiles": profiles})
    except (*_INVALID, OSError, RuntimeError, _SampleError) as exc:
        reason = str(exc) if isinstance(exc, _SampleError) else f"CLI sampling failed ({type(exc).__name__})"
        return old, {"sampling": reason}
