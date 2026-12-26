"""Sample the signed Antigravity Desktop Hub against a disposable loopback gateway."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from time import monotonic, sleep
from typing import Any
from uuid import UUID
import zlib

from mpcore.process import run_argv

from ._runtime_probe import (
    INVALID_SAMPLE_ERRORS as _INVALID,
    SAMPLE_LIMIT as _LIMIT,
    SANDBOX_EXEC,
    TMP_ROOT as _TMP_ROOT,
    decode_json_payload,
    pin_signed_binary,
    require_binary_unchanged,
)
from .agy import DEFAULT_DESKTOP_APP

CLI_MODELS: dict[str, str] = {
    "gemini": "gemini-3-pro",
    "claude": "claude-opus-4-6-thinking",
}
_SIGNER = 'anchor apple generic and identifier "language_server" and certificate leaf[subject.OU] = "EQHXZ8M8AV"'
_RPC_SERVICE = "/exa.language_server_pb.LanguageServerService/"
_DESKTOP_BINARY = Path("Contents/Resources/bin/language_server")
_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)+(?:,[0-9]+)?")
_LEAK = re.compile(
    r"/Users/|/private/|/tmp/|/var/folders/|127\.0\.0\.1:|[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}", re.I
)
# Only the main agent carries user slash-command guidance; a delegated Hub subagent drops it and may omit UI-only skills.
_SLASH = re.compile(r"^<slash_commands>\n.*?^</slash_commands>\n", re.M | re.S)
_SKILLS = re.compile(r"^<skills>\n(.*?)^</skills>\n", re.M | re.S)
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
    return decode_json_payload(payload, limit=_LIMIT, oversized_message="oversized CLI request")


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
    if len(_SLASH.findall(expected)) > 1:
        raise _SampleError("subagent system differs from parent")
    expected_no_slash = _SLASH.sub("", expected)
    if base != expected_no_slash:
        p_skills = _SKILLS.findall(expected_no_slash)
        c_skills = _SKILLS.findall(base)
        if (
            len(p_skills) == 1
            and len(c_skills) <= 1
            and _SKILLS.sub("", base) == _SKILLS.sub("", expected_no_slash)
            and (not c_skills or set(c_skills[0].splitlines()) <= set(p_skills[0].splitlines()))
        ):
            pass
        else:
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


def _hub_rpc(port: int, csrf: str, method: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    """Invoke one authenticated ConnectRPC JSON method on the sandboxed Desktop Hub language_server."""
    conn = HTTPConnection("127.0.0.1", port, timeout=max(0.5, timeout))
    try:
        conn.request(
            "POST",
            f"{_RPC_SERVICE}{method}",
            json.dumps(payload),
            {"Content-Type": "application/json", "x-codeium-csrf-token": csrf},
        )
        resp = conn.getresponse()
        raw = resp.read(_LIMIT + 1)
    finally:
        conn.close()
    if resp.status != 200 or len(raw) > _LIMIT:
        raise _SampleError(f"Desktop Hub RPC {method} failed ({resp.status})")
    data = json.loads(raw) if raw else {}
    if not isinstance(data, dict):
        raise _SampleError(f"Desktop Hub RPC {method} returned non-object")
    return data


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _is_title_generator(body: Any) -> bool:
    if not isinstance(body, dict):
        return False
    si = body.get("systemInstruction")
    if not isinstance(si, dict):
        return False
    parts = si.get("parts")
    if not isinstance(parts, list):
        return False
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str))
    return "conversation title generator" in text.lower()


def _hub_sandbox_policy(home: str, gw_port: int, ls_port: int) -> str:
    real_homes = sorted({str(Path.home()), str(Path.home().resolve())})
    deny_homes = "".join(f'(deny file-read* file-write* (subpath "{h}"))' for h in real_homes)
    return (
        '(version 1)(allow default)(deny network*)'
        f'{deny_homes}'
        f'(allow file-read* file-write* (subpath "{home}"))'
        '(allow network-bind network-inbound (local ip "localhost:*"))'
        f'(allow network-outbound (remote ip "localhost:{gw_port}") (remote ip "localhost:{ls_port}"))'
    )


def _terminate_pg(proc: subprocess.Popen[bytes]) -> None:
    with suppress(OSError):
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        with suppress(OSError):
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        with suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=2)


def _launch(
    binary: Path,
    version: str,
    model: str,
    prompt: str,
    key: str,
    deadline: float,
    reply: Reply,
    *,
    budget: float = 25,
    done: Event | None = None,
) -> tuple[str, str, bool]:
    """Run one sandboxed Desktop Hub cascade whose only reachable peer is an authenticated loopback receiver."""
    expected_path = f"/v1beta/models/{model}:streamGenerateContent"
    csrf = secrets.token_hex(16)
    finished = done or Event()
    failures: list[None] = []
    lock = Lock()
    title_sse = (
        f'data: {json.dumps({"candidates": [{"content": {"role": "model", "parts": [{"text": "Probe"}]}, "finishReason": "STOP"}]})}\r\n\r\n'
    ).encode()

    class Receiver(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_GET(self) -> None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self) -> None:
            route = self.path.partition("?")[0]
            if route != expected_path:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.headers.get("Authorization") != f"Bearer {key}":
                failures.append(None)
                self.send_error(403)
                return
            try:
                size = int(self.headers.get("Content-Length", "-1"))
            except ValueError:
                failures.append(None)
                self.send_error(400)
                return
            if size < 0 or size > _LIMIT:
                failures.append(None)
                self.send_error(413 if size > _LIMIT else 400)
                return
            raw = self.rfile.read(size)
            if (self.headers.get("Content-Encoding") or "").lower() == "gzip":
                try:
                    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
                    raw = decompressor.decompress(raw, _LIMIT + 1)
                    if len(raw) > _LIMIT or decompressor.unconsumed_tail:
                        failures.append(None)
                        self.send_error(413)
                        return
                except zlib.error:
                    failures.append(None)
                    self.send_error(400)
                    return
            try:
                parsed = json.loads(raw)
            except ValueError:
                failures.append(None)
                self.send_error(400)
                return
            if _is_title_generator(parsed):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(title_sse)))
                self.end_headers()
                self.wfile.write(title_sse)
                return
            try:
                with lock:
                    status, kind, data = reply(home, self.path, raw)
            except (*_INVALID, OSError, EOFError, zlib.error):
                failures.append(None)
                self.send_error(400)
                return
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with TemporaryDirectory(dir=_TMP_ROOT, prefix="agy-hub-probe-") as home:
        work = Path(home) / "work"
        work.mkdir()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        gw_port = int(srv.server_address[1])
        ls_port = _free_loopback_port()
        worker = Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        worker.start()
        policy = _hub_sandbox_policy(home, gw_port, ls_port)
        env = {
            "HOME": home,
            "TMPDIR": home,
            "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "AGY_LLM_GATEWAY_URL": f"http://127.0.0.1:{gw_port}",
            "AGY_LLM_GATEWAY_MODELS": model,
            "AGY_LLM_GATEWAY_API_KEY": key,
        }
        argv = [
            SANDBOX_EXEC, "-p", policy, str(binary),
            "--standalone",
            "--override_ide_name", "antigravity",
            "--subclient_type", "hub",
            "--override_ide_version", version,
            "--override_user_agent_name", "antigravity",
            "--http_server_port", str(ls_port),
            "--csrf_token", csrf,
            "--app_data_dir", "antigravity",
            "--api_server_url", f"http://127.0.0.1:{gw_port}",
            "--cloud_code_endpoint", f"http://127.0.0.1:{gw_port}",
        ]
        end_at = min(monotonic() + budget, deadline)
        if end_at <= monotonic():
            srv.shutdown()
            srv.server_close()
            raise _SampleError("Desktop Hub sampling timed out")
        proc = subprocess.Popen(
            argv,
            env=env,
            cwd=work,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            ready = False
            while monotonic() < end_at:
                if proc.poll() is not None:
                    break
                try:
                    with socket.create_connection(("127.0.0.1", ls_port), timeout=0.1):
                        ready = True
                        break
                except OSError:
                    sleep(0.05)
            if not ready:
                raise _SampleError("Desktop Hub language_server failed to listen")
            cfg = _hub_rpc(ls_port, csrf, "GetCascadeModelConfigData", {}, end_at - monotonic())
            configs = cfg.get("clientModelConfigs")
            model_ref = next(
                (m["modelOrAlias"] for m in (configs if isinstance(configs, list) else [])
                 if isinstance(m, dict) and m.get("label") == model and isinstance(m.get("modelOrAlias"), dict)),
                None,
            )
            if model_ref is None:
                raise _SampleError(f"Desktop Hub model {model} unavailable")
            sc = _hub_rpc(
                ls_port, csrf, "StartCascade",
                {"source": "CORTEX_TRAJECTORY_SOURCE_INTERACTIVE_CASCADE", "workspaceUris": [f"file://{work}"]},
                end_at - monotonic(),
            )
            cascade_id = sc.get("cascadeId")
            if not isinstance(cascade_id, str) or not cascade_id:
                raise _SampleError("Desktop Hub StartCascade returned no cascadeId")
            _hub_rpc(
                ls_port, csrf, "SendUserCascadeMessage",
                {
                    "cascadeId": cascade_id,
                    "items": [{"text": prompt}],
                    "cascadeConfig": {"plannerConfig": {"requestedModel": model_ref}},
                },
                end_at - monotonic(),
            )
            remaining = max(0.0, end_at - monotonic())
            if not finished.wait(timeout=remaining):
                raise _SampleError("Desktop Hub sampling timed out")
        except (OSError, HTTPException, ValueError) as exc:
            if isinstance(exc, _SampleError):
                raise
            raise _SampleError(f"Desktop Hub RPC error ({type(exc).__name__})") from None
        finally:
            _terminate_pg(proc)
            srv.shutdown()
            srv.server_close()
            worker.join(timeout=1)
        return home, csrf, bool(failures)


def _capture(binary: Path, version: str, model: str, prompt: str, deadline: float) -> dict[str, Any]:
    """Accept one authenticated synthetic turn from Desktop Hub and end the cascade cleanly."""
    key, marker = secrets.token_hex(24), secrets.token_hex(16)
    error = json.dumps({"error": {"code": 400, "message": marker, "status": "INVALID_ARGUMENT"}}).encode()
    samples: list[dict[str, Any]] = []
    done = Event()

    def reply(home: str, path: str, payload: bytes) -> tuple[int, str, bytes]:
        if samples:
            raise ValueError("duplicate Desktop Hub turn")
        samples.append(_normalize(payload, home, key, prompt))
        done.set()
        return 400, "application/json", error

    home, csrf, failed = _launch(binary, version, model, prompt, key, deadline, reply, done=done)
    if failed or len(samples) != 1 or csrf in json.dumps(samples[0], ensure_ascii=False):
        raise _SampleError("Desktop Hub did not send one valid first turn")
    return samples[0]


def _capture_subagent(
    binary: Path, version: str, model: str, profile: dict[str, Any], deadline: float
) -> dict[str, Any]:
    """Answer the main turn with ``invoke_subagent`` and record the delegated child's first request."""
    key, ack, lead, task, role = (secrets.token_hex(n) for n in (24, 16, 16, 16, 8))
    seen: dict[str, Any] = {}
    served: list[None] = []
    done = Event()

    def reply(home: str, path: str, payload: bytes) -> tuple[int, str, bytes]:
        served.append(None)
        body = _decode(payload)
        turns = body["contents"]
        parts: list[dict[str, Any]] = [{"text": ack}]
        if len(served) > 8:
            raise ValueError("too many Desktop Hub turns")
        if len(turns) == 1:
            first = "".join(part.get("text", "") for part in turns[0]["parts"])
            kind = "parent" if lead in first else "child" if task in first else None
            if kind is None or kind in seen:
                raise ValueError("unexpected Desktop Hub turn")
            seen[kind] = body
            if kind == "parent":
                args = {"TypeName": "self", "Role": role, "Prompt": task}
                parts = [{"functionCall": {"name": "invoke_subagent", "args": args}}]
            else:
                done.set()
        elif "parent" not in seen:
            raise ValueError("unexpected Desktop Hub turn")
        chunk = json.dumps({
            "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP", "index": 0}],
            "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2},
            "modelVersion": model,
        })
        if "alt=sse" in path.partition("?")[2].split("&"):
            return 200, "text/event-stream", f"data: {chunk}\r\n\r\n".encode()
        return 200, "application/json", f"[{chunk}]".encode()

    home, csrf, failed = _launch(binary, version, model, lead, key, deadline, reply, budget=35, done=done)
    if failed or seen.keys() != {"parent", "child"}:
        raise _SampleError("Desktop Hub did not run one valid subagent turn")
    try:
        return _subagent_delta(seen["parent"], seen["child"], home, profile, (key, lead, task, role, ack, csrf))
    except _INVALID:
        raise _SampleError("invalid Desktop Hub subagent request") from None


@contextmanager
def _pinned(binary: Path, digest: str) -> Iterator[Path]:
    """Pin verified signed bytes in a private directory across isolated launches."""
    with pin_signed_binary(
        binary,
        digest,
        name="language_server",
        prefix="agy-hub-",
        signer=_SIGNER,
        tmp_root=_TMP_ROOT,
        runner=run_argv,
        error_type=_SampleError,
        changed_message="Desktop Hub changed during extraction",
        signature_message="Desktop Hub signature verification failed",
    ) as pinned:
        yield pinned


def _sample(binary: Path, digest: str, version: str, *, pinned: Path | None = None) -> dict[str, Any]:
    """Sample both families twice from one pinned copy and require identical normalized profiles."""
    deadline = monotonic() + 60
    with (nullcontext(pinned) if pinned is not None else _pinned(binary, digest)) as exe:
        profiles: dict[str, Any] = {}
        for family, model in CLI_MODELS.items():
            first = _capture(exe, version, model, "Return the word OK.", deadline)
            repeat = _capture(exe, version, model, "Respond with READY.", deadline)
            if json.dumps(first, sort_keys=True) != json.dumps(repeat, sort_keys=True):
                raise _SampleError("inconsistent Desktop Hub samples")
            profiles[family] = first
        return profiles


def _sample_subagents(
    binary: Path, digest: str, version: str, profiles: dict[str, Any], *, pinned: Path | None = None
) -> dict[str, Any]:
    """Record, per family, how a delegated ``self`` subagent request extends the sampled main profile."""
    deadline = monotonic() + 90
    subagents: dict[str, Any] = {}
    with (nullcontext(pinned) if pinned is not None else _pinned(binary, digest)) as exe:
        for family, model in CLI_MODELS.items():
            try:
                first = _capture_subagent(exe, version, model, profiles[family], deadline)
                if first != _capture_subagent(exe, version, model, profiles[family], deadline):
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
    require_binary_unchanged(binary, stamp, _SampleError, "Desktop Hub changed during sampling")


def _with_subagents(
    runtime: dict[str, Any],
    binary: Path,
    stamp: os.stat_result,
    drift: dict[str, str],
    *,
    pinned: Path | None = None,
) -> RuntimeSelection:
    """Attach once-per-SHA subagent evidence; any failure records ``{}`` and leaves the profiles untouched."""
    try:
        subagents = _sample_subagents(
            binary, runtime["sha256"], runtime["version"], runtime["profiles"], pinned=pinned
        )
        _require_unchanged(binary, stamp)
        _check_subagents(subagents, runtime["profiles"])
    except (*_INVALID, OSError, RuntimeError, _SampleError) as exc:
        subagents = {}
        drift = {**drift, "subagents": _reason(exc, f"Desktop Hub subagent sampling failed ({type(exc).__name__})")}
    return {**runtime, "subagents": subagents}, drift


def sync_cli_runtime(desktop: dict[str, Any], previous: Any, *, check: bool) -> RuntimeSelection:
    """Refresh sampled Desktop Hub profiles on binary SHA miss while preserving last-good evidence on drift.

    Subagent evidence is sampled once per binary SHA: after newly promoted profiles, or alone for a
    cached record that predates it.  A recorded ``{}`` is never retried until the SHA changes.
    """
    old, drift = select_cli_runtime(None, previous) if previous else (None, {})
    version, digest = desktop.get("version"), desktop.get("sha256")
    canonical = DEFAULT_DESKTOP_APP / _DESKTOP_BINARY
    try:
        if (
            sys.platform != "darwin"
            or not _VERSION.fullmatch(version or "")
            or desktop.get("path") != str(canonical)
        ):
            return old, {"sampling": "canonical Desktop Hub unavailable"} if previous else {}
        binary = Path(desktop["path"])
        stamp = binary.stat()
        if binary.resolve(strict=True) != binary or not binary.is_file() or not os.access(binary, os.X_OK):
            raise _SampleError("unexpected Desktop Hub installation")
        if old and old["sha256"] == digest:
            current = {**old, "version": version}
            if "subagents" in old:
                return current, drift
            if check:
                return current, {**drift, "subagents": "Desktop Hub subagent sampling pending"}
            return _with_subagents(current, binary, stamp, drift)
        if check:
            raise _SampleError("Desktop Hub sampling pending")
        with _pinned(binary, digest) as pinned:
            profiles = _sample(binary, digest, version, pinned=pinned)
            _require_unchanged(binary, stamp)
            candidate = {"version": version, "sha256": digest, "profiles": profiles}
            selected, drift = select_cli_runtime(old, candidate)
            if selected is candidate:
                return _with_subagents(selected, binary, stamp, drift, pinned=pinned)
            return selected, drift
    except (*_INVALID, OSError, RuntimeError, _SampleError) as exc:
        return old, {"sampling": _reason(exc, f"Desktop Hub sampling failed ({type(exc).__name__})")}
