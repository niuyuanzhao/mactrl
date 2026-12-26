"""Isolated Antigravity Desktop Hub sampling and feature-record cache tests."""

from copy import deepcopy
import gzip
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import plistlib
from threading import Thread
from time import monotonic
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from mpcore.fs import sha256_hex
from mpgateway.features import agy, agy_runtime as runtime
from test_agy_features_sync import _synthetic_agy_binary

_SAMPLE_SUBAGENTS = runtime._sample_subagents
REMINDER = ('<subagent_reminder>\nYou are running as a subagent, invoked by a caller agent (name: "parent", '
            "id: \"{}\"). Always use the caller's id as the Recipient.\n</subagent_reminder>")


def _subagents(profiles):
    return {family: {"reminder": REMINDER.format("$CALLER_ID"),
                     "functions": [fn["name"] for fn in request["tools"][0]["functionDeclarations"][:-1]]}
            for family, request in profiles.items()}


def _request(home="$SANDBOX_HOME", cid="$SESSION_ID"):
    def tool(name, required, **fields):
        props = {k: {"type": v} if isinstance(v, str) else v for k, v in fields.items()}
        return {"name": name, "description": name, "parameters": {
            "type": "OBJECT", "properties": props, "required": required.split()}}

    pair = tool("pair", "Target Replacement", Target="STRING", Replacement="STRING")["parameters"]
    declarations = [
        tool("read_file", "Path", Path="STRING", StartLine="INTEGER", EndLine="INTEGER", ByteOffset="INTEGER"),
        tool("write_file", "Path Content", Path="STRING", Content="STRING", Append="BOOLEAN", Overwrite="BOOLEAN"),
        tool("edit_file", "Path", Path="STRING", Target="STRING", Replacement="STRING",
             Edits={"type": "ARRAY", "items": pair}),
        tool("run_command", "CommandLine toolSummary WaitMsBeforeAsync", CommandLine="STRING", toolSummary="STRING",
             WaitMsBeforeAsync="INTEGER", IsDaemon="BOOLEAN", NotificationTimeoutSeconds="INTEGER"),
        tool("search_web", "query", query="STRING"),
    ]
    stable = "".join(f"<{s}>\nExample\n</{s}>\n" for s in
                     ("identity", "guidelines", "communication_style"))
    system = stable + f"<user_information>\nWorkspace: {home}/work\nConversation ID: {cid}\n</user_information>"
    return {"systemInstruction": {"parts": [{"text": system}]},
            "tools": [{"functionDeclarations": declarations}], "contents": []}


def _write_plist(app_dir: Path, version: str) -> None:
    plist = app_dir / "Contents" / "Info.plist"
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_bytes(plistlib.dumps({"CFBundleShortVersionString": version}))


@pytest.fixture
def installation(tmp_path, monkeypatch):
    app = tmp_path.resolve() / "Antigravity.app"
    desk = app / "Contents" / "Resources" / "bin" / "language_server"
    desk.parent.mkdir(parents=True)
    desk.write_bytes(_synthetic_agy_binary())
    desk.chmod(0o700)
    _write_plist(app, "2.43.1")
    monkeypatch.setattr(runtime, "DEFAULT_DESKTOP_APP", app)
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(runtime, "_TMP_ROOT", str(tmp_path))
    monkeypatch.setattr(runtime, "run_argv", lambda *a, **kw: pytest.fail("unexpected executable"))
    monkeypatch.setattr(runtime, "_sample_subagents", lambda binary, digest, version, profiles, **kw: _subagents(profiles))
    return tmp_path / "features.json", dict(desktop_path=desk, cli_path=tmp_path / "missing-cli", cpa_path=tmp_path / "missing")


def _fake_pinned(binary: Path, _digest: str):
    from contextlib import nullcontext
    return nullcontext(binary)


def test_sync_cache_repair_and_retry(installation, monkeypatch):
    target, options = installation
    calls = []

    def sample(binary, digest, version, **_kw):
        calls.append(digest)
        assert binary == options["desktop_path"] and version == "2.43.1"
        if len(calls) in (3, 4):
            raise OSError("private process output")
        return {"gemini": _request(), "claude": _request()}

    monkeypatch.setattr(runtime, "_pinned", _fake_pinned)
    monkeypatch.setattr(runtime, "_sample", sample)
    assert agy.sync(target, check=True, **options).status == "changed"
    assert not target.exists() and not calls
    assert agy.sync(target, **options).changed
    doc = agy.load_definitions(target)
    block = doc["extracted"]
    profiles = {"gemini": _request(), "claude": _request()}
    assert block["cli_runtime"] == {"sha256": block["desktop"]["sha256"], "version": "2.43.1",
                                    "profiles": profiles, "subagents": _subagents(profiles)}
    before = target.stat()
    assert agy.sync(target, **options).status == "ok"
    assert target.stat().st_mtime_ns == before.st_mtime_ns and len(calls) == 1

    del block["cli_runtime"]["profiles"]["claude"]
    target.write_text(json.dumps(doc))
    assert agy.sync(target, **options).changed and len(calls) == 2
    desk = options["desktop_path"]
    desk.write_bytes(desk.read_bytes() + b"\0updated")
    for changed in (True, False):
        result = agy.sync(target, **options)
        assert result.ok and result.changed is changed and "last-good" in result.message
        assert "private process output" not in str(result)
        saved = agy.load_definitions(target)["extracted"]
        assert saved["cli_runtime"]["sha256"] == calls[0]
        assert saved["cli_runtime_drift"] == {"sampling": "Desktop Hub sampling failed (OSError)"}
    assert agy.sync(target, **options).changed
    assert target.stat().st_ino == before.st_ino
    assert len(calls) == 5 and calls[0] == calls[1] != calls[2] == calls[3] == calls[4]
    saved = agy.load_definitions(target)["extracted"]
    assert saved["cli_runtime"]["sha256"] == calls[-1] and "sampling" not in saved.get("cli_runtime_drift", {})


def test_excludes_custom_roots_symlinks_and_other_hosts(installation, monkeypatch):
    target, options = installation
    desk = options["desktop_path"]
    # Non-canonical desktop_path skips sampling cleanly (no cli_runtime written).
    other = desk.parent / "other_ls"
    other.write_bytes(desk.read_bytes())
    other.chmod(0o700)
    assert agy.sync(target, **{**options, "desktop_path": other}).ok
    assert "cli_runtime" not in agy.load_definitions(target)["extracted"]

    # Symlinked canonical binary is rejected with warning.
    desk.rename(other)
    desk.symlink_to(other)
    assert agy.sync(target, **options).details["cli_runtime_warning"]
    desk.unlink()
    other.rename(desk)

    monkeypatch.setattr(runtime.sys, "platform", "linux")
    assert agy.sync(target, **options).ok
    assert "cli_runtime" not in agy.load_definitions(target)["extracted"]


def test_refuses_bad_digest_signature_and_unstable_pair(installation, monkeypatch):
    target, options = installation
    with pytest.raises(runtime._SampleError, match="changed"):
        runtime._sample(options["desktop_path"], "0" * 64, "2.43.1")

    def verify(argv, **kwargs):
        assert argv[0] == "/usr/bin/sandbox-exec" and "(deny network*)" in argv[2]
        assert argv[3] == "/usr/bin/codesign" and runtime._SIGNER in argv[-2]
        assert Path(argv[-1]) != options["desktop_path"]
        assert kwargs["timeout"] <= 20
        return SimpleNamespace(returncode=1 if not target.exists() else 0)

    monkeypatch.setattr(runtime, "run_argv", verify)
    assert "signature" in agy.sync(target, **options).message
    samples = iter([_request(), _request(), _request(), _request("different")])
    monkeypatch.setattr(runtime, "_capture", lambda *args: next(samples))
    assert "inconsistent" in agy.sync(target, **options).message
    assert "cli_runtime" not in agy.load_definitions(target)["extracted"]


def _start_fake_hub_daemon(ls_port: int, csrf: str, on_send):
    """Run a tiny loopback ConnectRPC server mimicking language_server for isolated Hub tests."""
    class RpcHandler(BaseHTTPRequestHandler):
        def log_message(self, *_a):
            return

        def do_POST(self):
            assert self.headers.get("x-codeium-csrf-token") == csrf
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            body = json.loads(raw) if raw else {}
            method = self.path.rsplit("/", 1)[-1]
            if method == "GetCascadeModelConfigData":
                resp = {"clientModelConfigs": [{"label": "test", "modelOrAlias": {"model": "MODEL_TEST"}}]}
            elif method == "StartCascade":
                resp = {"cascadeId": str(uuid4())}
            elif method == "SendUserCascadeMessage":
                resp = {}
                Thread(target=on_send, args=(body,), daemon=True).start()
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            data = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = ThreadingHTTPServer(("127.0.0.1", ls_port), RpcHandler)
    th = Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    th.start()
    return srv, th


class _FakeProc:
    def __init__(self, srv, th):
        self.pid = 999999
        self._srv = srv
        self._th = th
        self._done = False

    def poll(self):
        return 0 if self._done else None

    def wait(self, timeout=None):
        self._done = True
        self._srv.shutdown()
        self._srv.server_close()
        self._th.join(timeout=1)
        return 0


@pytest.mark.parametrize("case", ["success", "unauthorized", "duplicate", "timeout", "csrf_leak", "incomplete"])
def test_loopback_handshake_and_cleanup(case, installation, monkeypatch):
    homes = []
    incomplete = HTTPConnection("127.0.0.1", timeout=2)
    monkeypatch.setenv("AGY_LLM_GATEWAY_API_KEY", "must-not-inherit")
    monkeypatch.setenv("HTTPS_PROXY", "must-not-inherit")
    monkeypatch.setattr(runtime, "_terminate_pg", lambda p: p.wait())

    def fake_popen(argv, *, env, cwd, stdout, stderr, start_new_session):
        home = Path(env["HOME"])
        homes.append(home)
        assert env["TMPDIR"] == str(home) and cwd == home / "work"
        assert "must-not-inherit" not in env.values()
        assert argv[0] == "/usr/bin/sandbox-exec" and "(deny network*)" in argv[2]
        assert "--subclient_type" in argv and argv[argv.index("--subclient_type") + 1] == "hub"
        assert "--app_data_dir" in argv and argv[argv.index("--app_data_dir") + 1] == "antigravity"
        ls_port = int(argv[argv.index("--http_server_port") + 1])
        csrf = argv[argv.index("--csrf_token") + 1]
        url = urlsplit(env["AGY_LLM_GATEWAY_URL"])
        assert url.hostname == "127.0.0.1" and url.port
        assert f'(remote ip "localhost:{url.port}")' in argv[2]
        assert f'(remote ip "localhost:{ls_port}")' in argv[2]
        token = env["AGY_LLM_GATEWAY_API_KEY"]
        assert token not in argv

        def on_send(msg):
            if case == "timeout":
                return
            if case == "incomplete":
                incomplete.port = url.port
                incomplete.send(b"POST /v1beta/models/test:streamGenerateContent HTTP/1.1\r\nContent-Length:")
                return
            prompt_text = msg["items"][0]["text"]
            # First fire a concurrent title-generator call to verify Receiver ignores it cleanly!
            title_body = {
                "systemInstruction": {"parts": [{"text": "You are a conversation title generator."}]},
                "contents": [{"role": "user", "parts": [{"text": prompt_text}]}],
            }
            c0 = HTTPConnection(url.hostname, url.port, timeout=2)
            try:
                c0.request("POST", "/v1beta/models/test:streamGenerateContent?alt=sse",
                           json.dumps(title_body).encode(), {"Authorization": f"Bearer {token}"})
                r0 = c0.getresponse()
                assert r0.status == 200
                r0.read()
            finally:
                c0.close()

            raw = _request(str(home), str(uuid4()))
            raw["contents"] = [{"role": "user", "parts": [{"text": f"<USER_REQUEST>\n{prompt_text}\n</USER_REQUEST>"}]}]
            if case == "csrf_leak":
                raw["tools"][0]["functionDeclarations"][0]["description"] = csrf
            send_token = token if case != "unauthorized" else "wrong"
            for _ in range(2 if case == "duplicate" else 1):
                c1 = HTTPConnection(url.hostname, url.port, timeout=2)
                try:
                    c1.request("POST", "/v1beta/models/test:streamGenerateContent?alt=sse",
                               gzip.compress(json.dumps(raw).encode()),
                               {"Authorization": f"Bearer {send_token}", "Content-Encoding": "gzip"})
                    r1 = c1.getresponse()
                    assert r1.status == (403 if case == "unauthorized" else 400)
                    r1.read()
                finally:
                    c1.close()

        srv, th = _start_fake_hub_daemon(ls_port, csrf, on_send)
        return _FakeProc(srv, th)

    monkeypatch.setattr(runtime.subprocess, "Popen", fake_popen)
    budget_deadline = monotonic() + (0.6 if case in ("timeout", "unauthorized", "incomplete") else 10)
    args = (installation[1]["desktop_path"], "2.43.1", "test", "synthetic prompt", budget_deadline)
    if case == "success":
        assert runtime._capture(*args) == _request()
    else:
        try:
            with pytest.raises(runtime._SampleError):
                runtime._capture(*args)
        finally:
            incomplete.close()
    assert homes and not homes[0].exists()


def test_rejects_leaks_extra_turns_and_expansion(monkeypatch):
    home, cid = "/private/tmp/synthetic", str(uuid4())
    body = _request(home, cid)
    body["contents"] = [{"role": "user", "parts": [{"text": "synthetic prompt"}]}]
    for value in ("synthetic key", "synthetic prompt", cid, home, str(Path("/Users") / "example"), "127.0.0.1:1234"):
        body["tools"][0]["functionDeclarations"][0]["description"] = value
        with pytest.raises(ValueError):
            runtime._normalize(json.dumps(body).encode(), home, "synthetic key", "synthetic prompt")
    body["tools"] = _request()["tools"]
    with pytest.raises(ValueError, match="synthetic turn"):
        runtime._normalize(json.dumps(body).encode(), home, "key", "unrelated turn")
    body["contents"].append({"role": "model"})
    with pytest.raises(ValueError):
        runtime._normalize(json.dumps(body).encode(), home, "key", "prompt")
    monkeypatch.setattr(runtime, "_LIMIT", 128)
    with pytest.raises(ValueError, match="oversized"):
        runtime._normalize(gzip.compress(b" " * 129), home, "key", "prompt")


def test_rejects_cached_conversation_history(installation, monkeypatch):
    target, options = installation
    monkeypatch.setattr(runtime, "_pinned", _fake_pinned)
    monkeypatch.setattr(runtime, "_sample", lambda *args, **kw: {"gemini": _request(), "claude": _request()})
    assert agy.sync(target, **options).ok
    doc = agy.load_definitions(target)
    doc["extracted"]["cli_runtime"]["profiles"]["gemini"]["contents"] = [{"role": "user"}]
    target.write_text(json.dumps(doc))
    assert agy.sync(target, check=True, **options).status == "changed"
    assert agy.load_definitions(target) == doc
    assert agy.sync(target, **options).changed
    assert agy.load_definitions(target)["extracted"]["cli_runtime"]["profiles"]["gemini"] == _request()


def test_rejects_install_replaced_mid_sample(installation, monkeypatch):
    target, options = installation
    monkeypatch.setattr(runtime, "_pinned", _fake_pinned)

    def replace_desk(binary, digest, version, **_kw):
        replacement = binary.with_suffix(".new")
        replacement.write_bytes(binary.read_bytes() + b"updated")
        replacement.chmod(0o700)
        replacement.replace(binary)
        return {"gemini": _request(), "claude": _request()}

    monkeypatch.setattr(runtime, "_sample", replace_desk)
    result = agy.sync(target, **options)
    assert result.ok and "changed during sampling" in result.message
    assert "cli_runtime" not in agy.load_definitions(target)["extracted"]


@pytest.mark.parametrize("family", ["gemini", "claude"])
def test_core_rejection_keeps_pair_reports_diff_and_recovers(installation, monkeypatch, family):
    target, options = installation
    profiles = {"gemini": _request(), "claude": _request()}
    monkeypatch.setattr(runtime, "_pinned", _fake_pinned)
    monkeypatch.setattr(runtime, "_sample", lambda *args, **kw: profiles)
    assert agy.sync(target, **options).ok
    previous = agy.load_definitions(target)["extracted"]["cli_runtime"]
    desk = options["desktop_path"]
    desk.write_bytes(desk.read_bytes() + b"\0changed")
    check = agy.sync(target, check=True, **options)
    assert "pending" in check.message and "last-good" in check.message
    assert agy.load_definitions(target)["extracted"]["cli_runtime"] == previous
    schema = profiles[family]["tools"][0]["functionDeclarations"][0]["parameters"]
    schema["required"].append("ExtraField")
    schema["properties"]["ExtraField"] = {"type": "STRING"}
    for changed in (True, False):
        stamp = target.stat().st_mtime_ns
        result = agy.sync(target, **options)
        saved = agy.load_definitions(target)["extracted"]
        assert result.changed is changed and result.ok
        assert "last-good" in result.message and "ExtraField" in result.message
        assert saved["cli_runtime"] == previous and saved["desktop"]["sha256"] != previous["sha256"]
        assert "ExtraField" in saved["cli_runtime_drift"][family + ".read_file"]
        assert result.details["cli_runtime_drift"] == saved["cli_runtime_drift"]
        if not changed:
            assert target.stat().st_mtime_ns == stamp
    profiles[family] = _request()
    assert agy.sync(target, **options).changed
    saved = agy.load_definitions(target)["extracted"]
    assert saved["cli_runtime"]["sha256"] == saved["desktop"]["sha256"]
    assert family + ".read_file" not in saved.get("cli_runtime_drift", {})


def test_non_core_drift_promoted_and_reported_on_cache_hit(installation, monkeypatch):
    target, options = installation
    profiles = {"gemini": _request(), "claude": _request()}
    profiles["claude"]["tools"][0]["functionDeclarations"][-1]["parameters"]["required"].append("ExtraField")
    monkeypatch.setattr(runtime, "_pinned", _fake_pinned)
    monkeypatch.setattr(runtime, "_sample", lambda *args, **kw: profiles)
    assert agy.sync(target, **options).changed
    monkeypatch.setattr(runtime, "_sample", lambda *args, **kw: pytest.fail("repeated successful capture"))
    result = agy.sync(target, **options)
    saved = agy.load_definitions(target)["extracted"]
    assert result.ok and not result.changed and "per-tool" in result.message
    assert saved["cli_runtime"]["profiles"] == profiles
    assert "ExtraField" in saved["cli_runtime_drift"]["claude.search_web"]
    assert "gemini.search_web" not in saved["cli_runtime_drift"]


def test_bad_core_with_no_valid_predecessor_never_published(installation, monkeypatch):
    target, options = installation
    profiles = {"gemini": _request(), "claude": _request()}
    profiles["gemini"]["tools"][0]["functionDeclarations"].pop(0)
    monkeypatch.setattr(runtime, "_pinned", _fake_pinned)
    monkeypatch.setattr(runtime, "_sample", lambda *args, **kw: profiles)
    monkeypatch.setattr(runtime, "_sample_subagents", lambda *args, **kw: pytest.fail("rejected profiles delegated"))
    result = agy.sync(target, **options)
    assert "static fallback" in result.message and "gemini.read_file" in result.message
    saved = agy.load_definitions(target)
    assert "cli_runtime" not in saved["extracted"]
    invalid = {"version": "1.0", "sha256": "a" * 64, "profiles": deepcopy(profiles)}
    saved["extracted"]["cli_runtime"] = invalid
    target.write_text(json.dumps(saved))
    assert agy.sync(target, **options).changed
    assert "cli_runtime" not in agy.load_definitions(target)["extracted"]


def test_non_canonical_desktop_keeps_verified_runtime(installation, monkeypatch):
    target, options = installation
    monkeypatch.setattr(runtime, "_pinned", _fake_pinned)
    monkeypatch.setattr(runtime, "_sample", lambda *args, **kw: {"gemini": _request(), "claude": _request()})
    assert agy.sync(target, **options).ok
    previous = agy.load_definitions(target)["extracted"]["cli_runtime"]
    other = options["desktop_path"].parent / "other_ls"
    other.write_bytes(options["desktop_path"].read_bytes())
    other.chmod(0o700)
    result = agy.sync(target, **{**options, "desktop_path": other})
    assert "last-good" in result.message and "unavailable" in result.message
    assert agy.load_definitions(target)["extracted"]["cli_runtime"] == previous


@pytest.mark.parametrize("field", ["sha256", "version", "template", "profiles"])
def test_invalid_evidence_is_not_saved_or_reused(field):
    good = {"sha256": "a" * 64, "version": "2.43.1", "profiles": {"gemini": _request(), "claude": _request()}}
    bad = deepcopy(good)
    if field == "template":
        part = bad["profiles"]["claude"]["systemInstruction"]["parts"][0]
        part["text"] = part["text"].replace("identity", "unknown")
    else:
        bad[field] = "invalid"
    selected, drift = runtime.select_cli_runtime(good, bad)
    assert selected is good and "sampling" in drift
    assert runtime.select_cli_runtime(bad, bad)[0] is None


def test_matching_digest_across_version_bumps(installation, monkeypatch):
    target, options = installation
    monkeypatch.setattr(runtime, "_pinned", _fake_pinned)
    monkeypatch.setattr(runtime, "_sample", lambda *args, **kw: {"gemini": _request(), "claude": _request()})
    assert agy.sync(target, **options).ok
    previous = agy.load_definitions(target)["extracted"]["cli_runtime"]
    monkeypatch.setattr(runtime, "_sample", lambda *args, **kw: pytest.fail("unnecessary Hub launch"))
    _write_plist(runtime.DEFAULT_DESKTOP_APP, "2.44.0")
    assert agy.sync(target, **options).changed
    assert agy.load_definitions(target)["extracted"]["cli_runtime"] == {**previous, "version": "2.44.0"}


def _baseline(profiles):
    """Per-tool drift the synthetic profiles always carry (they omit the optional tools)."""
    return runtime.select_cli_runtime(None, {"sha256": "a" * 64, "version": "2.43.1", "profiles": profiles})[1]


def _parent(home="$SANDBOX_HOME", cid="$SESSION_ID"):
    request = _request(home, cid)
    part = request["systemInstruction"]["parts"][0]
    extra = (
        "<slash_commands>\n/goal\n</slash_commands>\n"
        "<skills>\n- core: keep\n- ui-plugin-navigation: desktop only\n</skills>\n"
    )
    part["text"] = part["text"].replace("<user_information>", extra + "<user_information>")
    return request


@pytest.mark.parametrize("case", ["success", "missing", "anonymous", "extra", "path", "uuid", "tools", "stale",
                                  "timeout"])
def test_subagent_loopback_delegation_and_cleanup(case, installation, monkeypatch):
    homes = []
    profile = _parent()
    if case == "stale":
        profile["tools"][0]["functionDeclarations"][0]["description"] = "stale"
    monkeypatch.setattr(runtime, "_terminate_pg", lambda p: p.wait())

    def post(url, key, body):
        client = HTTPConnection(url.hostname, url.port, timeout=2)
        try:
            client.request("POST", "/v1beta/models/test:streamGenerateContent?alt=sse",
                           gzip.compress(json.dumps(body).encode()),
                           {"Authorization": f"Bearer {key}", "Content-Encoding": "gzip"})
            response = client.getresponse()
            assert response.status == 200 and response.getheader("Content-Type") == "text/event-stream"
            data = response.read()
        finally:
            client.close()
        assert data.startswith(b"data: ") and data.endswith(b"\r\n\r\n")
        (part,) = json.loads(data[6:])["candidates"][0]["content"]["parts"]
        return part

    def fake_popen(argv, *, env, cwd, stdout, stderr, start_new_session):
        home = Path(env["HOME"])
        homes.append(home)
        ls_port = int(argv[argv.index("--http_server_port") + 1])
        csrf = argv[argv.index("--csrf_token") + 1]
        url, key = urlsplit(env["AGY_LLM_GATEWAY_URL"]), env["AGY_LLM_GATEWAY_API_KEY"]
        assert argv[0] == "/usr/bin/sandbox-exec" and "(deny network*)" in argv[2]
        assert cwd == home / "work" and key not in argv

        def on_send(msg):
            caller, own = str(uuid4()), str(uuid4())
            parent = _parent(str(home), caller)
            parent["contents"] = [{"role": "user", "parts": [{"text": f"<USER_REQUEST>\n{msg['items'][0]['text']}\n</USER_REQUEST>"}]}]
            call = post(url, key, parent)["functionCall"]
            assert call["name"] == "invoke_subagent" and call["args"]["TypeName"] == "self"
            if case == "timeout":
                return
            # Hub parent gets tool ack before child turn arrives.
            parent["contents"] += [{"role": "model", "parts": [{"functionCall": call}]},
                                   {"role": "user", "parts": [{"text": "Subagent launched."}]}]
            assert "text" in post(url, key, parent)
            # Child drops <slash_commands> and UI-only skill line, keeps <skills> subset.
            child = _request(str(home), own)
            part = child["systemInstruction"]["parts"][0]
            part["text"] = part["text"].replace("<user_information>", "<skills>\n- core: keep\n</skills>\n<user_information>")
            reminder = REMINDER.format("someone" if case == "anonymous" else caller)
            leak = {"path": "/var/folders/example ", "uuid": f"{uuid4()} "}.get(case, "")
            reminder = reminder.replace("Always", leak + "Always")
            if case == "extra":
                part["text"] = part["text"].replace("<user_information>", "<extra>\nX\n</extra>\n<user_information>")
            if case != "missing":
                part["text"] += "\n" + reminder
            child["tools"][0]["functionDeclarations"].pop()
            if case == "tools":
                child["tools"][0]["functionDeclarations"][0]["description"] = "changed"
            message = f"<SYSTEM_MESSAGE>\n[Message] sender={caller} content={call['args']['Prompt']}\n</SYSTEM_MESSAGE>"
            child["contents"] = [{"role": "user", "parts": [{"text": message}]}]
            assert "text" in post(url, key, child)

        srv, th = _start_fake_hub_daemon(ls_port, csrf, on_send)
        return _FakeProc(srv, th)

    monkeypatch.setattr(runtime.subprocess, "Popen", fake_popen)
    budget_deadline = monotonic() + (0.6 if case == "timeout" else 10)
    args = (installation[1]["desktop_path"], "2.43.1", "test", profile, budget_deadline)
    reasons = {"missing": "reminder missing", "anonymous": "caller id", "extra": "differs from parent",
               "path": "local data", "uuid": "local data", "tools": "tool declarations", "stale": "sampled profile",
               "timeout": "timed out"}
    if case == "success":
        assert runtime._capture_subagent(*args) == {
            "reminder": REMINDER.format("$CALLER_ID"),
            "functions": ["read_file", "write_file", "edit_file", "run_command"]}
    else:
        with pytest.raises(runtime._SampleError, match=reasons[case]):
            runtime._capture_subagent(*args)
    assert homes and not homes[0].exists()


def test_subagent_sampling_pins_verified_bytes_and_requires_stable_pairs(installation, monkeypatch):
    desk = installation[1]["desktop_path"]
    digest = sha256_hex(desk.read_bytes())
    with pytest.raises(runtime._SampleError, match="changed"):
        _SAMPLE_SUBAGENTS(desk, "0" * 64, "2.43.1", {})
    codesign = "/usr/bin/codesign"
    monkeypatch.setattr(runtime, "run_argv", lambda argv, **kw: SimpleNamespace(returncode=int(argv[3] != codesign)))
    seen = []

    def capture(binary, version, model, profile, deadline):
        assert binary != desk and binary.read_bytes() == desk.read_bytes() and version == "2.43.1" and profile == {"model": model}
        seen.append(binary)
        return {"reminder": model, "functions": [len(seen) if unstable and "claude" in model else 0]}

    monkeypatch.setattr(runtime, "_capture_subagent", capture)
    profiles = {family: {"model": model} for family, model in runtime.CLI_MODELS.items()}
    unstable = True
    with pytest.raises(runtime._SampleError, match="^claude: inconsistent subagent samples$"):
        _SAMPLE_SUBAGENTS(desk, digest, "2.43.1", profiles)
    unstable = False
    assert _SAMPLE_SUBAGENTS(desk, digest, "2.43.1", profiles) == {
        family: {"reminder": model, "functions": [0]} for family, model in runtime.CLI_MODELS.items()}
    assert len(seen) == 8 and not seen[0].exists()


def test_older_record_gains_subagents_without_resampling_profiles(installation, monkeypatch):
    target, options = installation
    profiles = {"gemini": _request(), "claude": _request()}
    monkeypatch.setattr(runtime, "_pinned", _fake_pinned)
    monkeypatch.setattr(runtime, "_sample", lambda *args, **kw: profiles)
    assert agy.sync(target, **options).changed
    doc = agy.load_definitions(target)
    del doc["extracted"]["cli_runtime"]["subagents"]
    target.write_text(json.dumps(doc))
    monkeypatch.setattr(runtime, "_sample", lambda *args, **kw: pytest.fail("profiles resampled"))
    calls = []

    def sample_subagents(binary, digest, version, given, **_kw):
        calls.append(digest)
        assert binary == options["desktop_path"] and version == "2.43.1" and given == profiles
        return _subagents(given)

    monkeypatch.setattr(runtime, "_sample_subagents", sample_subagents)
    check = agy.sync(target, check=True, **options)
    assert check.status == "changed" and "subagent sampling pending" in check.message and not calls
    assert agy.load_definitions(target) == doc
    assert agy.sync(target, **options).changed and calls == [doc["extracted"]["desktop"]["sha256"]]
    saved = agy.load_definitions(target)["extracted"]
    assert saved["cli_runtime"] == {**doc["extracted"]["cli_runtime"], "subagents": _subagents(profiles)}
    assert saved["cli_runtime_drift"] == doc["extracted"]["cli_runtime_drift"] == _baseline(profiles)
    assert agy.sync(target, **options).status == "ok" and len(calls) == 1


@pytest.mark.parametrize("failure", ["sample", "os"])
def test_unavailable_subagents_recorded_once_per_sha(installation, monkeypatch, failure):
    target, options = installation
    profiles = {"gemini": _request(), "claude": _request()}
    calls = []

    def broken(binary, digest, version, given, **_kw):
        calls.append(digest)
        raise runtime._SampleError("gemini: subagent reminder missing") if failure == "sample" else OSError("private")

    monkeypatch.setattr(runtime, "_pinned", _fake_pinned)
    monkeypatch.setattr(runtime, "_sample", lambda *args, **kw: profiles)
    monkeypatch.setattr(runtime, "_sample_subagents", broken)
    reason = "gemini: subagent reminder missing" if failure == "sample" else "Desktop Hub subagent sampling failed (OSError)"
    result = agy.sync(target, **options)
    saved = agy.load_definitions(target)["extracted"]
    assert result.ok and result.changed and reason in result.message and "private" not in str(result)
    assert saved["cli_runtime"]["profiles"] == profiles and saved["cli_runtime"]["subagents"] == {}
    assert saved["cli_runtime"]["sha256"] == saved["desktop"]["sha256"]
    assert saved["cli_runtime_drift"] == {**_baseline(profiles), "subagents": reason}
    monkeypatch.setattr(runtime, "_sample", lambda *args, **kw: pytest.fail("profiles resampled"))
    for check in (True, False, False):
        assert agy.sync(target, check=check, **options).ok
    saved = agy.load_definitions(target)["extracted"]
    assert len(calls) == 1 and saved["cli_runtime"]["subagents"] == {}
    assert saved["cli_runtime_drift"] == _baseline(profiles)
    desk = options["desktop_path"]
    desk.write_bytes(desk.read_bytes() + b"\0updated")
    monkeypatch.setattr(runtime, "_sample", lambda *args, **kw: profiles)
    monkeypatch.setattr(runtime, "_sample_subagents", lambda binary, digest, version, given, **_kw: _subagents(given))
    assert agy.sync(target, **options).changed
    saved = agy.load_definitions(target)["extracted"]
    assert saved["cli_runtime"]["subagents"] == _subagents(profiles)
    assert saved["cli_runtime"]["sha256"] == saved["desktop"]["sha256"] != calls[0]


@pytest.mark.parametrize("field", ["shape", "families", "reminder", "caller", "twice", "path", "uuid", "template",
                                   "functions"])
def test_invalid_subagent_evidence_keeps_profiles(field):
    profiles = {"gemini": _request(), "claude": _request()}
    good = {"sha256": "a" * 64, "version": "2.43.1", "profiles": profiles, "subagents": _subagents(profiles)}
    assert runtime.select_cli_runtime(None, good)[0] is good
    assert runtime.select_cli_runtime(None, {**good, "subagents": {}}) == ({**good, "subagents": {}},
                                                                          _baseline(profiles))
    bad = deepcopy(good)
    entry = bad["subagents"]["claude"]
    if field == "shape":
        bad["subagents"] = ["gemini"]
    elif field == "families":
        del bad["subagents"]["gemini"]
    elif field == "reminder":
        entry["reminder"] = entry["reminder"].removesuffix("</subagent_reminder>")
    elif field == "functions":
        entry["functions"].append("ask_question")
    else:
        extra = {"caller": "", "twice": "$CALLER_ID ", "path": "/private/tmp/x ", "uuid": f"{uuid4()} ",
                 "template": "{{x}} "}[field]
        entry["reminder"] = entry["reminder"].replace("$CALLER_ID", "parent" if field == "caller" else "$CALLER_ID")
        entry["reminder"] = entry["reminder"].replace("Always", extra + "Always")
    selected, drift = runtime.select_cli_runtime(good, bad)
    reason = drift.pop("subagents")
    assert selected == {**good, "subagents": {}} and drift == _baseline(profiles)
    assert reason
