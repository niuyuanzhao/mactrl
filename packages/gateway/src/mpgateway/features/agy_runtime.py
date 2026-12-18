"""Sample the signed Homebrew Antigravity CLI against a disposable loopback gateway."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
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
_LEAK = re.compile(
    r"/Users/|/private/|/tmp/|/var/folders/|127\.0\.0\.1:|[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}", re.I
)
# Only the main agent carries user slash-command guidance; a delegated subagent drops the whole section.
_SLASH = re.compile(r"^<slash_commands>\n.*?^</slash_commands>\n", re.M | re.S)
_REMINDER = re.compile(r"<subagent_reminder>\n.+\n</subagent_reminder>", re.S)
RuntimeSelection = tuple[dict[str, Any] | None, dict[str, str]]
Reply = Callable[[str, str, bytes], tuple[int, str, bytes]]


class _SampleError(Exception):
    """A content-free sampling failure."""


def _reason(exc: BaseException, fallback: str) -> str:
    return str(exc) if isinstance(exc, _SampleError) else fallback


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
    if len(text.encode()) > _LIMIT or _LEAK.search(text):
        raise ValueError("unexpected local data in CLI profile")
    return text


def _decode(payload: bytes) -> Any:
    if payload.startswith(b"\x1f\x8b"):
        with gzip.open(io.BytesIO(payload)) as stream:
            payload = stream.read(_LIMIT + 1)
    if len(payload) > _LIMIT:
        raise ValueError("oversized CLI request")
    return json.loads(payload)


def _session(system: str, home: str) -> str:
    (cid,) = re.findall(r"^Conversation ID: ([0-9a-f-]{36})$", system, re.M)
    if str(UUID(cid)) != cid or f"{home}/work" not in system:
        raise ValueError("unknown CLI session")
    return cid


def _normalized(body: Any, home: str, key: str, prompt: str) -> tuple[dict[str, Any], str]:
    (turn,) = body["contents"]
    (part,) = turn["parts"]
    if turn["role"] != "user" or set(part) != {"text"} or prompt not in part["text"]:
        raise ValueError("expected one synthetic turn")
    (part,) = body["systemInstruction"]["parts"]
    cid = _session(part["text"], home)
    part["text"] = part["text"].replace(home, "$SANDBOX_HOME").replace(cid, "$SESSION_ID")
    request = {"systemInstruction": {"parts": [part]}, "tools": body["tools"], "contents": []}
    text = _validate(request)
    if any(marker in text for marker in (key, prompt, home, cid)):
        raise ValueError("synthetic input in CLI profile")
    return request, cid


def _normalize(payload: bytes, home: str, key: str, prompt: str) -> dict[str, Any]:
    return _normalized(_decode(payload), home, key, prompt)[0]


def _check_subagent(entry: Any, profile: dict[str, Any]) -> None:
    """Validate one ``{"reminder", "functions"}`` delta against the main profile it extends."""
    if not isinstance(entry, dict) or set(entry) != {"reminder", "functions"}:
        raise ValueError("invalid subagent evidence")
    reminder, functions = entry["reminder"], entry["functions"]
    declared = {fn["name"] for tool in profile["tools"] for fn in tool["functionDeclarations"]}
    if (
        not isinstance(reminder, str)
        or len(reminder.encode()) > 65536
        or not _REMINDER.fullmatch(reminder)
        or len(re.findall(r"</?subagent_reminder>", reminder)) != 2
    ):
        raise _SampleError("subagent reminder malformed")
    if reminder.count("$CALLER_ID") != 1:
        raise _SampleError("subagent reminder lacks one caller id")
    if re.search(r"\$(?:SESSION_ID|SANDBOX_HOME)", reminder) or _LEAK.search(reminder):
        raise _SampleError("unexpected local data in subagent reminder")
    if re.search(r"\$\{|\{\{|\x00", reminder):  # The harness would silently drop such a section.
        raise _SampleError("unsafe template text in subagent reminder")
    if (
        not isinstance(functions, list)
        or not functions
        or len(set(functions)) != len(functions)
        or not set(functions) <= declared
    ):
        raise _SampleError("subagent functions not declared by parent")


def _check_subagents(subagents: Any, profiles: dict[str, Any]) -> None:
    """``{}`` records an unavailable attempt; otherwise both families must carry a valid delta."""
    if not isinstance(subagents, dict) or (subagents and subagents.keys() != CLI_MODELS.keys()):
        raise ValueError("invalid subagent evidence")
    for family, entry in subagents.items():
        try:
            _check_subagent(entry, profiles[family])
        except _SampleError as exc:
            raise _SampleError(f"{family}: {exc}") from None


def _subagent_delta(
    parent: Any, child: Any, home: str, profile: dict[str, Any], markers: tuple[str, ...]
) -> dict[str, Any]:
    """Reduce the delegated child request to its reminder and function subset, proving nothing else changed."""
    key, lead, task = markers[:3]
    request, caller = _normalized(parent, home, key, lead)
    if json.dumps(request, sort_keys=True) != json.dumps(profile, sort_keys=True):
        raise _SampleError("subagent parent differs from sampled profile")
    (turn,) = child["contents"]
    (part,) = turn["parts"]
    if turn["role"] != "user" or set(part) != {"text"} or task not in part["text"]:
        raise ValueError("expected one delegated turn")
    (part,) = child["systemInstruction"]["parts"]
    own = _session(part["text"], home)
    if set(part) != {"text"} or own == caller:
        raise ValueError("unknown subagent session")
    system = part["text"].replace(home, "$SANDBOX_HOME").replace(own, "$SESSION_ID").replace(caller, "$CALLER_ID")
    base, separator, rest = system.rpartition("\n<subagent_reminder>\n")
    if not separator or not system.endswith("\n</subagent_reminder>"):
        raise _SampleError("subagent reminder missing")
    expected = request["systemInstruction"]["parts"][0]["text"]
    if len(_SLASH.findall(expected)) > 1 or base != _SLASH.sub("", expected):
        raise _SampleError("subagent system differs from parent")
    parents = {fn["name"]: json.dumps(fn) for tool in request["tools"] for fn in tool["functionDeclarations"]}
    if not isinstance(child["tools"], list) or any(set(tool) != {"functionDeclarations"} for tool in child["tools"]):
        raise ValueError("invalid subagent tools")
    declarations = [fn for tool in child["tools"] for fn in tool["functionDeclarations"]]
    if any(parents.get(fn["name"]) != json.dumps(fn) for fn in declarations):
        raise _SampleError("subagent tool declarations differ from parent")
    entry = {"reminder": "<subagent_reminder>\n" + rest, "functions": [fn["name"] for fn in declarations]}
    _check_subagent(entry, profile)
    if any(marker in entry["reminder"] for marker in (*markers, home)):
        raise _SampleError("synthetic input in subagent reminder")
    return entry


def _launch(
    binary: Path, model: str, prompt: str, key: str, deadline: float, reply: Reply,
    *, budget: float = 12, wait: str = "6s",
) -> tuple[Any, str, bool]:
    """Run one sandboxed CLI print turn whose only reachable peer is an authenticated loopback receiver.

    ``reply(home, path, payload)`` answers each authenticated request with ``(status, content type, body)``;
    anything it raises is recorded and answered with a bare 400.  Returns ``(process, home, failed)``.
    """
    failures: list[None] = []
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
                failures.append(None)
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
                if not 0 < size <= _LIMIT:
                    raise ValueError
                payload = self.rfile.read(size)
                if len(payload) != size:
                    raise ValueError
                status, kind, data = reply(home, self.path, payload)
            except (*_INVALID, OSError, EOFError, zlib.error):
                failures.append(None)
                self.send_error(400)
                return
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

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
            while not done.is_set():
                server.handle_request()

        timeout = min(budget, deadline - monotonic())
        if timeout <= 0.0:
            raise _SampleError("CLI sampling timed out")
        worker = Thread(target=receive, daemon=True)
        worker.start()
        try:
            proc = run_argv(
                [
                    _SANDBOX, "-p", policy, str(binary), "--model", model,
                    "--print-timeout", wait, "--disable-slash-commands", "-p", prompt,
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
        return proc, home, bool(failures)


def _capture(binary: Path, model: str, prompt: str, deadline: float) -> dict[str, Any]:
    """Accept one authenticated synthetic turn and make the CLI acknowledge a terminal error."""
    key, marker = secrets.token_hex(24), secrets.token_hex(16)
    error = json.dumps({"error": {"code": 400, "message": marker, "status": "INVALID_ARGUMENT"}}).encode()
    samples: list[dict[str, Any]] = []

    def reply(home: str, path: str, payload: bytes) -> tuple[int, str, bytes]:
        if samples:
            raise ValueError("duplicate CLI turn")
        samples.append(_normalize(payload, home, key, prompt))
        return 400, "application/json", error

    proc, _, failed = _launch(binary, model, prompt, key, deadline, reply)
    if failed or len(samples) != 1 or marker.encode() not in proc.stderr + proc.stdout:
        raise _SampleError("CLI did not send one valid first turn")
    return samples[0]


def _capture_subagent(binary: Path, model: str, profile: dict[str, Any], deadline: float) -> dict[str, Any]:
    """Answer the main turn with ``invoke_subagent`` and record the delegated child's first request."""
    key, ack, lead, task, role = (secrets.token_hex(n) for n in (24, 16, 16, 16, 8))
    seen: dict[str, Any] = {}
    served: list[None] = []

    def reply(home: str, path: str, payload: bytes) -> tuple[int, str, bytes]:
        served.append(None)
        body = _decode(payload)
        turns = body["contents"]
        parts = [{"text": ack}]
        if len(served) > 8:
            raise ValueError("too many CLI turns")
        if len(turns) == 1:
            first = "".join(part.get("text", "") for part in turns[0]["parts"])
            kind = "parent" if lead in first else "child" if task in first else None
            if kind is None or kind in seen:
                raise ValueError("unexpected CLI turn")
            seen[kind] = body
            if kind == "parent":
                args = {"TypeName": "self", "Role": role, "Prompt": task}
                parts = [{"functionCall": {"name": "invoke_subagent", "args": args}}]
        elif "parent" not in seen:
            raise ValueError("unexpected CLI turn")
        chunk = json.dumps({
            "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP", "index": 0}],
            "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2},
            "modelVersion": model,
        })
        if "alt=sse" in path.partition("?")[2].split("&"):
            return 200, "text/event-stream", f"data: {chunk}\r\n\r\n".encode()
        return 200, "application/json", f"[{chunk}]".encode()

    proc, home, failed = _launch(binary, model, lead, key, deadline, reply, budget=20, wait="15s")
    if failed or seen.keys() != {"parent", "child"} or ack.encode() not in proc.stderr + proc.stdout:
        raise _SampleError("CLI did not run one valid subagent turn")
    try:
        return _subagent_delta(seen["parent"], seen["child"], home, profile, (key, lead, task, role, ack))
    except _INVALID:
        raise _SampleError("invalid CLI subagent request") from None


@contextmanager
def _pinned(binary: Path, digest: str) -> Iterator[Path]:
    """Pin verified signed bytes in a private directory across isolated launches."""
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
        yield pinned


def _sample(binary: Path, digest: str) -> dict[str, Any]:
    """Sample both families twice from one pinned copy and require identical normalized profiles."""
    deadline = monotonic() + 20
    with _pinned(binary, digest) as pinned:
        profiles: dict[str, Any] = {}
        for family, model in CLI_MODELS.items():
            first = _capture(pinned, model, "Return the word OK.", deadline)
            repeat = _capture(pinned, model, "Respond with READY.", deadline)
            if json.dumps(first, sort_keys=True) != json.dumps(repeat, sort_keys=True):
                raise _SampleError("inconsistent CLI samples")
            profiles[family] = first
        return profiles


def _sample_subagents(binary: Path, digest: str, profiles: dict[str, Any]) -> dict[str, Any]:
    """Record, per family, how a delegated ``self`` subagent request extends the sampled main profile."""
    deadline = monotonic() + 60
    subagents: dict[str, Any] = {}
    with _pinned(binary, digest) as pinned:
        for family, model in CLI_MODELS.items():
            try:
                first = _capture_subagent(pinned, model, profiles[family], deadline)
                if first != _capture_subagent(pinned, model, profiles[family], deadline):
                    raise _SampleError("inconsistent subagent samples")
            except _SampleError as exc:
                raise _SampleError(f"{family}: {exc}") from None
            subagents[family] = first
    return subagents


def select_cli_runtime(previous: Any, candidate: Any) -> RuntimeSelection:
    """Promote a newly sampled dual-family CLI snapshot only when both core contracts pass.

    Optional ``subagents`` evidence never blocks or alters the profiles: when invalid it degrades to
    ``{}`` (unavailable for this SHA) with a ``subagents`` drift entry.
    """
    from mpgateway_harness.cli_codec import CLI_CORE_TOOLS, check_cli_profile_drift
    from mpgateway_harness.cli_system import extract_cli_skeleton

    try:
        profiles = candidate["profiles"]
        if (
            set(candidate) - {"subagents"} != {"version", "profiles", "sha256"}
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
            if "subagents" in candidate:
                try:
                    _check_subagents(candidate["subagents"], profiles)
                except (*_INVALID, _SampleError) as exc:
                    drift["subagents"] = _reason(exc, "invalid CLI subagent evidence")
                    candidate = {**candidate, "subagents": {}}
            return candidate, drift
    except (*_INVALID, _SampleError) as exc:
        drift = {"sampling": _reason(exc, "invalid CLI runtime evidence")}
    return (select_cli_runtime(None, previous)[0] if previous else None), drift


def _require_unchanged(binary: Path, stamp: os.stat_result) -> None:
    current = binary.stat()
    if not os.path.samestat(stamp, current) or stamp.st_ctime_ns != current.st_ctime_ns:
        raise _SampleError("CLI changed during sampling")


def _with_subagents(
    runtime: dict[str, Any], binary: Path, stamp: os.stat_result, drift: dict[str, str]
) -> RuntimeSelection:
    """Attach once-per-SHA subagent evidence; any failure records ``{}`` and leaves the profiles untouched."""
    try:
        subagents = _sample_subagents(binary, runtime["sha256"], runtime["profiles"])
        _require_unchanged(binary, stamp)
        _check_subagents(subagents, runtime["profiles"])
    except (*_INVALID, OSError, RuntimeError, _SampleError) as exc:
        subagents = {}
        drift = {**drift, "subagents": _reason(exc, f"CLI subagent sampling failed ({type(exc).__name__})")}
    return {**runtime, "subagents": subagents}, drift


def sync_cli_runtime(cli: dict[str, Any], previous: Any, *, check: bool) -> RuntimeSelection:
    """Refresh sampled CLI profiles on binary SHA miss while preserving last-good evidence on drift.

    Subagent evidence is sampled once per binary SHA: after newly promoted profiles, or alone for a
    cached record that predates it.  A recorded ``{}`` is never retried until the SHA changes.
    """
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
            current = {**old, "version": version}
            if "subagents" in old:
                return current, drift
            if check:
                return current, {**drift, "subagents": "CLI subagent sampling pending"}
            return _with_subagents(current, binary, stamp, drift)
        if check:
            raise _SampleError("CLI sampling pending")
        profiles = _sample(binary, digest)
        _require_unchanged(binary, stamp)
        candidate = {"version": version, "sha256": digest, "profiles": profiles}
        selected, drift = select_cli_runtime(old, candidate)
        return _with_subagents(selected, binary, stamp, drift) if selected is candidate else (selected, drift)
    except (*_INVALID, OSError, RuntimeError, _SampleError) as exc:
        return old, {"sampling": _reason(exc, f"CLI sampling failed ({type(exc).__name__})")}
