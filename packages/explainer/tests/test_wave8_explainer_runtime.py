"""Wave 8: the explainer runtime is built from bundle_settings and runs real turns end to end.

A fake Claude CLI executable stands in for `claude`; everything else (argv, child env with
managed settings and SecretRef-resolved secrets, ExplainTools MCP config, proposal queue,
retry, cancel, remediation delivery over a real Unix socket, Lean snippet classification)
is the production code path.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import socket
import stat
import sys
import threading
from typing import Any

import pytest
from tornado.httpclient import AsyncHTTPClient
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpcore.process import ProcessResult
from mpexplainer.bundle import ExplainerBundle
from mpexplainer.lean_snippet import LeanSnippetVerifier
from mpexplainer.tools_mcp import ExplainTools, ExplainToolsConfig, create_explain_tools_server
from mptranscripts.bundle import TranscriptsBundle
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig

_FETCH = {"Sec-Fetch-Site": "same-origin"}
_JSON = {**_FETCH, "Content-Type": "application/json"}
_SID = "11111111-2222-4333-8444-555555555555"

_FAKE_CLI = r'''
import json, os, sys
VERSION = "2.1.300"
if "--version" in sys.argv[1:]:
    print(VERSION + " (Claude Code)")
    sys.exit(0)

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

argv = sys.argv[1:]
session_id = "fake"
for i, arg in enumerate(argv):
    if arg in ("--session-id", "--resume") and i + 1 < len(argv):
        session_id = argv[i + 1]
mcp_config = argv[argv.index("--mcp-config") + 1] if "--mcp-config" in argv else ""
with open(os.environ["FAKE_DUMP"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({
        "argv": argv,
        "exe": sys.argv[0],
        "config_dir": os.environ.get("CLAUDE_CONFIG_DIR"),
        "base_url": os.environ.get("ANTHROPIC_BASE_URL"),
        "token": os.environ.get("ANTHROPIC_AUTH_TOKEN"),
        "unrelated_secret": os.environ.get("UNRELATED_API_KEY"),
    }) + "\n")

def propose(kind, payload):
    entry = json.load(open(mcp_config, encoding="utf-8"))["mcpServers"]["ExplainTools"]
    sys.path[:0] = entry["env"]["PYTHONPATH"].split(os.pathsep)
    from mpexplainer.tools_mcp import ExplainTools, ExplainToolsConfig
    cfg = ExplainToolsConfig.model_validate_json(open(entry["args"][-1], encoding="utf-8").read())
    tools = ExplainTools(cfg)
    if kind == "note":
        tools.propose_note_draft(**payload)
    else:
        tools.propose_remediation_draft(**payload)

for raw in sys.stdin:
    frame = json.loads(raw)
    kind = frame.get("type")
    if kind == "control_request":
        req = frame["request"]
        if req.get("subtype") == "interrupt":
            emit({"type": "control_response", "response": {"subtype": "success", "request_id": frame["request_id"], "response": {}}})
            emit({"type": "result", "subtype": "interrupted", "is_error": True, "result": "interrupted", "session_id": session_id})
            continue
        emit({"type": "control_response", "response": {"subtype": "success", "request_id": frame["request_id"], "response": {}}})
        if req.get("subtype") == "initialize":
            emit({"type": "system", "subtype": "init", "session_id": session_id, "model": "fake-model"})
        continue
    if kind != "user":
        continue
    content = frame["message"]["content"]
    text = content if isinstance(content, str) else " ".join(b.get("text", "") for b in content if b.get("type") == "text")
    question = text.rsplit("Question: ", 1)[-1]  # markers in replayed prior turns must not fire again
    if question.startswith("ASK_PEER:"):
        target = question.split(":", 1)[1].strip()
        emit({"type": "control_request", "request_id": "hook-peer", "request": {
            "subtype": "hook_callback", "callback_id": "explain_guard",
            "input": {"tool_name": "SendMessage", "tool_input": {"to": target, "message": "Is lemma 2 proven?"}}}})
        decision = "deny"
        for reply_raw in sys.stdin:
            reply = json.loads(reply_raw)
            if reply.get("type") == "control_response" and reply["response"].get("request_id") == "hook-peer":
                decision = reply["response"]["response"]["hookSpecificOutput"]["permissionDecision"]
                break
        emit({"type": "result", "subtype": "success", "is_error": False, "result": "asked:" + decision,
              "session_id": session_id})
        if decision == "allow":
            import time as _t
            _t.sleep(0.3)
            emit({"type": "user", "uuid": "peer-u-1", "message": {"role": "user", "content":
                  '<cross-session-message from="source">Lemma 2 is proven in section 3.</cross-session-message>'}})
            emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}})
            emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Follow-up: lemma confirmed"}}})
            emit({"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}})
            emit({"type": "assistant", "uuid": "peer-a-1", "message": {"role": "assistant", "content": []}})
            emit({"type": "result", "subtype": "success", "is_error": False, "result": "Follow-up: lemma confirmed",
                  "session_id": session_id})
        continue
    if "HANG" in question:
        emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}})
        continue
    if "PROPOSE_NOTE" in question:
        propose("note", {"title": "Jensen", "rel_path": "Math/Jensen.md", "content_md": "# Jensen\nConvexity."})
    if "PROPOSE_FIX" in question:
        propose("fix", {"target_sid": "''' + _SID + r'''", "summary": "gap", "command": "re-check lemma 2"})
    if "FAIL_AFTER_PROPOSAL" in question:
        propose("note", {"title": "Dropped", "rel_path": "Math/Dropped.md", "content_md": "dropped"})
        emit({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "boom", "session_id": session_id})
        continue
    answer = "Answer: " + text.rsplit("Question: ", 1)[-1]
    emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}})
    for piece in (answer[: len(answer) // 2], answer[len(answer) // 2 :]):
        emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": piece}}})
    emit({"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}})
    emit({"type": "result", "subtype": "success", "is_error": False, "result": answer, "session_id": session_id, "usage": {"output_tokens": 3}})
'''


class _Config(WorkspaceConfig):
    bundle_settings: dict[str, Any] = {}


def _write_fake_cli(tmp: Path) -> Path:
    path = tmp / "bin" / "claude"
    path.parent.mkdir(parents=True)
    path.write_text(f"#!{sys.executable}\n" + _FAKE_CLI, encoding="utf-8")
    path.chmod(0o755)
    return path


def _transcript_fixture(claude_dir: Path) -> Path:
    project = claude_dir / "projects" / "-work-proj"
    project.mkdir(parents=True)
    path = project / f"{_SID}.jsonl"
    records = [
        {"type": "user", "uuid": "u-1", "sessionId": _SID, "cwd": "/work/proj",
         "message": {"role": "user", "content": "Explain the spectral radius bound."}},
        {"type": "assistant", "uuid": "a-1", "sessionId": _SID,
         "message": {"role": "assistant", "content": [{"type": "text", "text": "It is at most the norm."}]}},
        {"type": "summary", "aiTitle": "Spectral notes"},
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _make(tmp: Path, *, extra: dict[str, Any] | None = None) -> tuple[_Config, Path]:
    tmp = tmp.resolve()
    for name in ("docs", "state", "cache"):
        (tmp / name).mkdir(exist_ok=True)
    claude_dir = tmp / "claude"
    _transcript_fixture(claude_dir)
    settings_file = claude_dir / "settings.json"
    settings_file.write_text(json.dumps({"env": {
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:9/fake", "ANTHROPIC_AUTH_TOKEN": "tok-from-settings",
        "UNMANAGED_KEY": "ignored",
    }}), encoding="utf-8")
    settings_file.chmod(0o600)
    dump = tmp / "dump.jsonl"
    explainer = {
        "claude_bin": str(_write_fake_cli(tmp)),
        "secret_env": {"ANTHROPIC_AUTH_TOKEN": {
            "name": "explainer-token", "source": "json_field", "location": str(settings_file),
            "key": "env.ANTHROPIC_AUTH_TOKEN", "require_mode_0600": True,
        }},
        "env": {"FAKE_DUMP": str(dump)},
        "turn_timeout_s": 20,
        **(extra or {}),
    }
    config = _Config(
        docs_root=tmp / "docs", state_dir=tmp / "state", cache_dir=tmp / "cache",
        tmux_socket=f"mp-test-{tmp.name}",
        bundle_settings={"explainer": explainer, "transcripts": {"claude_config_dir": str(claude_dir)}},
    )
    return config, dump


@asynccontextmanager
async def _serve(config: WorkspaceConfig, bundles: tuple):
    socks = bind_sockets(0, address="127.0.0.1")
    port = socks[0].getsockname()[1]
    config.allowed_origins.add(f"http://127.0.0.1:{port}")
    app = create_workspace_app(config, bundles=bundles)
    server = HTTPServer(app)
    server.add_sockets(socks)
    http = AsyncHTTPClient(force_instance=True)
    try:
        yield http, f"http://127.0.0.1:{port}"
    finally:
        server.stop()
        await asyncio.wait_for(server.close_all_connections(), 5)
        http.close()
        close_workspace_app(app)


async def _post(http: AsyncHTTPClient, url: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    resp = await http.fetch(url, method="POST", headers=_JSON, body=json.dumps(body), raise_error=False,
                            request_timeout=30)
    return resp.code, json.loads(resp.body or b"{}")


def _bundles(config: _Config) -> tuple[TranscriptsBundle, ExplainerBundle]:
    transcripts = TranscriptsBundle.from_workspace_config(config)
    explainer = ExplainerBundle.from_workspace_config(config, transcript_port=transcripts.store)
    return transcripts, explainer


def test_settings_built_runtime_streams_retries_cancels_and_settles_proposals(tmp_path: Path) -> None:
    config, dump = _make(tmp_path)
    transcripts, bundle = _bundles(config)
    assert bundle.runtime is not None, "from_workspace_config must build the real runtime"
    deltas: list[dict[str, Any]] = []

    async def exercise() -> None:
        sub = bundle.engine.subscribe()
        async with _serve(config, (transcripts, bundle)) as (http, base):
            code, first = await _post(http, base + "/api/explain/ask", {"question": "What is a norm?"})
            assert code == 200 and first["ok"] is True
            assert first["result"] == "Answer: What is a norm?"
            assert first["job"]["kind"] == "ask" and first["job"]["status"] == "completed"
            while True:
                try:
                    event = await asyncio.wait_for(sub.get(timeout=0.2), 1)
                except TimeoutError:
                    break
                if event.event == "explain_live_delta":
                    deltas.append(event.data)

            # The child ran with the legacy flags, managed env and the SecretRef-resolved token.
            spawn = json.loads(dump.read_text(encoding="utf-8").splitlines()[0])
            for flag in ("--forward-subagent-text", "--include-hook-events", "--replay-user-messages",
                         "--strict-mcp-config", "--mcp-config"):
                assert flag in spawn["argv"]
            assert spawn["argv"][spawn["argv"].index("--model") + 1] == "opus"
            assert spawn["argv"][spawn["argv"].index("--effort") + 1] == "xhigh"
            assert spawn["config_dir"] == str((tmp_path / "claude").resolve())
            assert spawn["base_url"] == "http://127.0.0.1:9/fake"
            assert spawn["token"] == "tok-from-settings"
            mcp_cfg = json.loads(Path(spawn["argv"][spawn["argv"].index("--mcp-config") + 1]).read_text())
            entry = mcp_cfg["mcpServers"]["ExplainTools"]
            assert entry["args"][:2] == ["-m", "mpexplainer.tools_mcp"]
            assert stat.S_IMODE(os.stat(entry["args"][-1]).st_mode) == 0o600

            # Retry runs a real second attempt and selects it.
            code, retry = await _post(http, base + "/api/explain/turn/retry",
                                      {"turn_id": first["turn_id"], "background": False})
            assert code == 200 and retry["ok"] is True and retry["job"]["generation"] == 2
            assert bundle.engine.get_turn_state(first["turn_id"]).attempt_id == retry["attempt_id"]

            # Cancel interrupts a hanging turn; the job ends canceled, not completed.
            code, hung = await _post(http, base + "/api/explain/ask", {"question": "HANG please", "background": True})
            assert code == 200 and hung["ok"] is True
            job_id = hung["job"]["job_id"]
            for _ in range(100):
                if bundle.runtime.is_busy():
                    break
                await asyncio.sleep(0.02)
            code, canceled = await _post(http, base + "/api/explain/job/cancel", {"job_id": job_id})
            assert code == 200 and canceled["ok"] is True and canceled["canceled"] is True
            for _ in range(200):
                if bundle.engine.get_job(job_id).status != "running":
                    break
                await asyncio.sleep(0.02)
            assert bundle.engine.get_job(job_id).status == "canceled"
            code, missing = await _post(http, base + "/api/explain/job/cancel", {"job_id": "nope"})
            assert code == 404

            # Proposals queued by ExplainTools during a successful turn become draft cards.
            code, noted = await _post(http, base + "/api/explain/ask", {"question": "PROPOSE_NOTE PROPOSE_FIX"})
            assert code == 200 and noted["ok"] is True
            notes = [d for d in bundle._note_drafts.values() if d["versions"][-1]["rel_path"] == "Math/Jensen.md"]
            assert len(notes) == 1 and notes[0]["turn_id"] == noted["turn_id"]
            fixes = list(bundle._remediation_drafts.values())
            assert len(fixes) == 1 and fixes[0]["target_sid"] == _SID and fixes[0]["command"] == "re-check lemma 2"

            # A failed turn discards its queued proposals (negative control).
            code, failed = await _post(http, base + "/api/explain/ask", {"question": "FAIL_AFTER_PROPOSAL"})
            assert failed["ok"] is False and failed["job"]["status"] == "failed"
            assert not any(d["versions"][-1]["rel_path"] == "Math/Dropped.md" for d in bundle._note_drafts.values())

            # Remediation with no live receiver reports the real failure instead of faking delivery.
            event_id = fixes[0]["event_id"]
            code, sent = await _post(http, base + "/api/explain/remediate", {"event_id": event_id, "action": "send"})
            assert code == 200 and sent["ok"] is False and sent["result"]["status"] == "session_offline"
        sub.close()
        await bundle.runtime.close()

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()
        transcripts.close()
    assert deltas and deltas[-1]["blocks"][0]["text"] == "Answer: What is a norm?"
    assert any(len(d["blocks"][0]["text"]) < len("Answer: What is a norm?") for d in deltas), "deltas must stream"


def test_config_persists_legacy_keys_and_reloads(tmp_path: Path) -> None:
    config, _dump = _make(tmp_path)
    transcripts, bundle = _bundles(config)

    async def exercise() -> None:
        async with _serve(config, (transcripts, bundle)) as (http, base):
            resp = await http.fetch(base + "/api/explain/config", headers=_FETCH)
            got = json.loads(resp.body)
            assert got["backend"] == "native_claude_code" and got["model_alias"] == "opus"
            assert [m["alias"] for m in got["native_models"]] == ["fable", "opus", "sonnet", "haiku"]
            code, saved = await _post(http, base + "/api/explain/config",
                                      {"main_route": "sonnet", "main_effort": "high", "peer_inquiry_enabled": True})
            assert code == 200 and saved["model_alias"] == "sonnet" and saved["main_effort"] == "high"
            code, bad = await _post(http, base + "/api/explain/config", {"model_alias": "gpt"})
            assert code == 400
        await bundle.runtime.close()

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()
        transcripts.close()
    persisted = json.loads((config.state_dir / "explain-config.json").read_text())
    assert persisted["model_alias"] == "sonnet" and persisted["peer_inquiry_enabled"] is True
    transcripts2, bundle2 = _bundles(config)
    try:
        assert bundle2.runtime.config.model_alias == "sonnet" and bundle2.runtime.config.effort == "high"
    finally:
        bundle2.close()
        transcripts2.close()


def _close_receiver(server: socket.socket, sock_path: str) -> None:
    server.close()
    os.unlink(sock_path)
    os.rmdir(os.path.dirname(sock_path))


def _live_receiver(claude_dir: Path, tmp: Path) -> tuple[threading.Thread, list[bytes], socket.socket, str]:
    """Register this process as a live Claude session with an authenticated inbox socket."""
    from mptranscripts.inbox import process_start

    sock_dir = Path("/tmp") / f"mp-inbox-{os.getpid()}-{tmp.name[-8:]}"
    sock_dir.mkdir(mode=0o700, exist_ok=True)
    sock_path = str(sock_dir / "inbox.sock")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(sock_path)
    server.listen(1)
    pid = os.getpid()
    started = process_start(pid)
    sessions = claude_dir / "sessions"
    sessions.mkdir(exist_ok=True)
    reg = sessions / f"{pid}.json"
    reg.write_text(json.dumps({"pid": pid, "sessionId": _SID, "messagingSocketPath": sock_path,
                               "procStart": started, "status": "idle"}))
    import hashlib

    key = sessions / f"{pid}.{hashlib.sha256(sock_path.encode()).hexdigest()}.key"
    key.write_text(json.dumps({"pid": pid, "procStart": started, "peerToken": "peer-token-1"}))
    key.chmod(0o600)
    received: list[bytes] = []

    def serve() -> None:
        try:
            conn, _ = server.accept()
        except OSError:
            return  # The test closed the listener without any delivery (negative control).
        with conn:
            chunks = []
            while chunk := conn.recv(65536):
                chunks.append(chunk)
            received.append(b"".join(chunks))

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return thread, received, server, sock_path


def test_remediation_is_delivered_into_the_verified_session_inbox(tmp_path: Path) -> None:
    config, _dump = _make(tmp_path)
    claude_dir = (tmp_path / "claude").resolve()
    thread, received, server, sock_path = _live_receiver(claude_dir, tmp_path)
    transcripts, bundle = _bundles(config)
    bundle.register_remediation_draft("fix-1", command="re-run the proof check", target_sid=_SID)

    async def exercise() -> None:
        async with _serve(config, (transcripts, bundle)) as (http, base):
            code, sent = await _post(http, base + "/api/explain/remediate", {"event_id": "fix-1", "action": "send"})
            assert code == 200, sent
            assert sent["ok"] is True and sent["status"] == "sent" and sent["result"]["status"] == "delivered"

    try:
        asyncio.run(exercise())
        thread.join(5)
    finally:
        _close_receiver(server, sock_path)
        bundle.close()
        transcripts.close()
    lines = received[0].decode().splitlines()
    assert json.loads(lines[0]) == {"type": "auth", "token": "peer-token-1"}
    envelope = json.loads(lines[1])
    assert envelope["type"] == "user" and envelope["priority"] == "next"
    assert "re-run the proof check" in envelope["message"]["content"]


def test_remediation_refuses_a_receiver_with_a_changed_process_identity(tmp_path: Path) -> None:
    config, _dump = _make(tmp_path)
    claude_dir = (tmp_path / "claude").resolve()
    thread, received, server, sock_path = _live_receiver(claude_dir, tmp_path)
    transcripts, bundle = _bundles(config)
    bundle.register_remediation_draft("fix-2", command="x", target_sid=_SID,
                                      expected_pid=os.getpid(), expected_proc_start="Mon Jan  1 00:00:00 2001")

    async def exercise() -> None:
        async with _serve(config, (transcripts, bundle)) as (http, base):
            code, sent = await _post(http, base + "/api/explain/remediate", {"event_id": "fix-2", "action": "send"})
            assert sent["ok"] is False and sent["result"]["status"] == "receiver_identity_changed"

    try:
        asyncio.run(exercise())
    finally:
        _close_receiver(server, sock_path)
        thread.join(5)
        bundle.close()
        transcripts.close()
    assert not received


def _lean_runner(outcome: str):
    def run(argv, *, timeout, max_output_bytes, cwd=None, env=None, input_bytes=None):
        if argv[1:] == ["--version"]:
            return ProcessResult(argv=list(argv), returncode=0, stdout=b"Lean (version 4.9.0)\n", stderr=b"",
                                 timed_out=False, duration_ms=1)
        source = input_bytes.decode()
        if "AXCHK" not in source:
            rc = 1 if outcome == "failed" else 0
            out = b"<stdin>:1:0: error: unknown identifier\n" if rc else b""
            return ProcessResult(argv=list(argv), returncode=rc, stdout=out, stderr=b"", timed_out=False, duration_ms=1)
        nonce = source.split('s!"', 1)[1].split("\\t", 1)[0]
        axioms = {"verified": "propext", "sorry": "sorryAx", "custom": "myAxiom"}[outcome]
        lines = f"{nonce}\tAX\tdemo\t{axioms}\n{nonce}\tDONE\t1\n"
        return ProcessResult(argv=list(argv), returncode=0, stdout=lines.encode(), stderr=b"", timed_out=False,
                             duration_ms=1)

    return run


@pytest.mark.parametrize(("outcome", "status"), [
    ("verified", "verified"), ("sorry", "partial_sorry"), ("custom", "custom_axioms"), ("failed", "failed"),
])
def test_lean_snippet_classification(tmp_path: Path, outcome: str, status: str) -> None:
    binary = tmp_path / "lean"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    verifier = LeanSnippetVerifier(tmp_path / "sandbox", executable=str(binary), runner=_lean_runner(outcome))
    result = verifier.verify("theorem demo : True := trivial\n")
    assert result["status"] == status
    assert result["verified"] is (status == "verified")


def test_lean_snippet_without_toolchain_or_mathlib_is_unavailable(tmp_path: Path) -> None:
    verifier = LeanSnippetVerifier(tmp_path / "sandbox", executable=str(tmp_path / "missing-lean"))
    assert verifier.verify("theorem t : True := trivial")["status"] == "unavailable"
    binary = tmp_path / "lean"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    with_bin = LeanSnippetVerifier(tmp_path / "sandbox", executable=str(binary), runner=_lean_runner("verified"))
    result = with_bin.verify("import Mathlib\ntheorem t : True := trivial")
    assert result["status"] == "unavailable" and result["needs_mathlib"] is True


def test_explain_tools_server_lists_eight_tools_and_reads_linked_transcripts(tmp_path: Path) -> None:
    tmp = tmp_path.resolve()
    claude_dir = tmp / "claude"
    _transcript_fixture(claude_dir)
    (tmp / "docs").mkdir()
    (tmp / "docs" / ".env").write_text("SECRET=1")
    cfg = ExplainToolsConfig(workspace_root=tmp / "docs", cache_dir=tmp / "cache", claude_config_dir=claude_dir)
    tools = ExplainTools.from_config(cfg)
    server = create_explain_tools_server(tools)

    async def exercise() -> None:
        names = sorted(t.name for t in await server.list_tools())
        assert names == sorted([
            "ws_read_pdf", "read_source_transcript", "read_explain_history",
            "kb_search", "kb_list_notes", "kb_read_note", "propose_note_draft", "propose_remediation_draft",
        ])
        page = (await server.call_tool("read_source_transcript", {"sid": _SID})).structured_content
        assert page["ok"] is True and [t["role"] for t in page["turns"]] == ["user", "assistant"]
        denied = (await server.call_tool("ws_read_pdf", {"rel_path": ".env"})).structured_content
        assert denied["ok"] is False
        kb = (await server.call_tool("kb_search", {"query": "x"})).structured_content
        assert kb == {"ok": False, "error": "Knowledge base is not configured."}

    asyncio.run(exercise())


_LEGACY_SCHEMA = """
CREATE TABLE turns (turn_id TEXT PRIMARY KEY, eid TEXT NOT NULL, seq INTEGER NOT NULL, created_at REAL NOT NULL,
    active_attempt_id TEXT NOT NULL DEFAULT '', excluded INTEGER NOT NULL DEFAULT 0,
    request_snapshot_json TEXT NOT NULL DEFAULT '{}');
CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, turn_id TEXT NOT NULL, version_num INTEGER NOT NULL,
    session_id TEXT NOT NULL DEFAULT '', resume_anchor_uuid TEXT NOT NULL DEFAULT '',
    user_entry_uuid TEXT NOT NULL DEFAULT '', assistant_entry_uuid TEXT NOT NULL DEFAULT '',
    model_alias TEXT NOT NULL DEFAULT '', effort TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'running',
    error_text TEXT NOT NULL DEFAULT '', blocks_json TEXT NOT NULL DEFAULT '[]', usage_json TEXT NOT NULL DEFAULT '{}',
    context_before_json TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, finished_at REAL NOT NULL DEFAULT 0);
CREATE TABLE proposals (proposal_id TEXT PRIMARY KEY, eid TEXT NOT NULL, turn_id TEXT NOT NULL, kind TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}', version INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'pending',
    skipped INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL);
"""


def test_import_legacy_explain_history(tmp_path: Path) -> None:
    import sqlite3

    from mpexplainer.engine import ExplainerEngine
    from mpexplainer.migrate import import_legacy_explain_history, main

    kb = tmp_path / "legacy-kb"
    kb.mkdir()
    conn = sqlite3.connect(kb / "explain_turns.sqlite")
    conn.executescript(_LEGACY_SCHEMA)
    snap = json.dumps({"question": "Why is the bound tight?", "source_sid": _SID, "model_alias": "opus", "effort": "xhigh"})
    conn.execute("INSERT INTO turns VALUES ('t1', 'main', 1, 1.0, 'a2', 0, ?)", (snap,))
    conn.execute("INSERT INTO turns VALUES ('t2', 'main', 2, 2.0, 'b1', 1, ?)", (json.dumps({"question": "q2"}),))
    text = json.dumps([{"type": "thinking", "thinking": "x"}, {"type": "text", "text": "Because of convexity."}])
    conn.execute("INSERT INTO attempts (attempt_id, turn_id, version_num, status, blocks_json, created_at) "
                 "VALUES ('a1', 't1', 1, 'failed', '[]', 1.0)")
    conn.execute("INSERT INTO attempts (attempt_id, turn_id, version_num, status, blocks_json, created_at) "
                 "VALUES ('a2', 't1', 2, 'done', ?, 1.5)", (text,))
    conn.execute("INSERT INTO attempts (attempt_id, turn_id, version_num, status, blocks_json, created_at) "
                 "VALUES ('b1', 't2', 1, 'done', ?, 2.0)", (json.dumps([{"type": "text", "text": "A2"}]),))
    conn.execute("INSERT INTO proposals VALUES ('p1', 'main', 't1', 'remediation_draft', ?, 1, 'sent', 0, 1, 1)",
                 (json.dumps({"target_sid": _SID, "command": "fix it", "summary": "s"}),))
    conn.commit()
    conn.close()
    (kb / "explain_config.json").write_text(json.dumps({"main_route": "reasoning", "peer_inquiry_enabled": True}))
    state = tmp_path / "state"

    counts = import_legacy_explain_history(kb, state)
    assert counts == {"turns": 2, "attempts": 3, "note_drafts": 0, "remediation_drafts": 1, "config": 1}
    data = json.loads((state / "explainer-state.json").read_text())
    events = data["sessions"]["main"]
    assert [e["question"] for e in events] == ["Why is the bound tight?", "q2"]
    assert events[0]["answer"] == "Because of convexity." and events[0]["status"] == "completed"
    assert data["excluded_turns"] == {"main": ["t2"]}
    assert data["remediation_drafts"]["p1"]["sent"] is True
    assert [a["status"] for a in events[0]["attempts"]] == ["failed", "done"]
    assert events[0]["attempts"][1]["blocks"][1]["text"] == "Because of convexity."
    from mpexplainer.stream import project_stream

    stream = project_stream("main", events, excluded={"t2"}, deleted=set(), note_drafts=[],
                            remediation_drafts=list(data["remediation_drafts"].values()), offset=None, limit=30)
    assert stream["events"][1]["active_version"] == 2 and stream["events"][1]["proposals"][0]["status"] == "sent"
    assert stream["events"][3]["excluded"] is True
    engine = ExplainerEngine(state / "explainer.sqlite3")
    try:
        selected = engine.get_turn_state("t1").attempt_id
        assert engine.get_job(selected).generation == 2 and engine.get_job(selected).result == "Because of convexity."
    finally:
        engine.close()
    config = json.loads((state / "explain-config.json").read_text())
    assert config["model_alias"] == "opus" and config["peer_inquiry_enabled"] is True
    # A second run refuses to clobber the imported history.
    with pytest.raises(FileExistsError):
        import_legacy_explain_history(kb, state)
    assert main(["--legacy-kb-dir", str(kb), "--state-dir", str(state), "--replace"]) == 0


@pytest.mark.skipif(not os.environ.get("MP_PARITY_LEGACY_ROOT"), reason="parity probe needs MP_PARITY_LEGACY_ROOT")
def test_parity_probe_imports_the_live_legacy_explain_history_read_only(tmp_path: Path) -> None:
    from mpexplainer.migrate import import_legacy_explain_history

    legacy_kb = Path("~/Library/Application Support/workspace/kb").expanduser()
    if not (legacy_kb / "explain_turns.sqlite").is_file():
        pytest.skip("no legacy explain history on this machine")
    before = (legacy_kb / "explain_turns.sqlite").stat().st_mtime_ns
    counts = import_legacy_explain_history(legacy_kb, tmp_path / "state")
    assert counts["turns"] >= 1
    assert (legacy_kb / "explain_turns.sqlite").stat().st_mtime_ns == before


def test_knowledge_settings_feed_note_approval_and_the_tools_server(tmp_path: Path) -> None:
    vault_dir = tmp_path.resolve() / "KnowledgeVault"
    (vault_dir / "Vault" / "Math").mkdir(parents=True)
    (vault_dir / "Vault" / "Math" / "Norms.md").write_text("# Norms\nThe operator norm bounds the spectral radius.\n")
    config, _dump = _make(tmp_path)
    config.bundle_settings["knowledge"] = {"vault_dir": str(vault_dir)}
    transcripts, bundle = _bundles(config)
    assert bundle._knowledge_services is not None

    async def exercise() -> None:
        async with _serve(config, (transcripts, bundle)) as (http, base):
            code, approved = await _post(http, base + "/api/explain/note/approve", {
                "rel_path": "Math/Jensen.md", "content": "# Jensen\nConvex functions.", "domain": "math",
            })
            assert code == 200 and approved["ok"] is True and approved["note"]["rel_path"] == "Math/Jensen.md"
            resp = await http.fetch(base + "/api/explain/config", headers=_FETCH)
            assert json.loads(resp.body)["vault_dir"] == str(vault_dir)

    try:
        asyncio.run(exercise())
        assert (vault_dir / "Vault" / "Math" / "Jensen.md").read_text() == "# Jensen\nConvex functions."
        assert any(e["kind"] == "note_approved" for e in bundle._knowledge_services.memory.events())
    finally:
        bundle.close()
        transcripts.close()
    tools_cfg = ExplainToolsConfig.model_validate_json(
        (config.cache_dir / "explain-runtime" / "tools-config.json").read_text())
    assert tools_cfg.knowledge == {"vault_dir": str(vault_dir)}
    tools = ExplainTools.from_config(tools_cfg)
    try:
        found = tools.kb_search("spectral radius operator norm")
        assert found["ok"] is True and found["hits"][0]["source_id"] == "Math/Norms.md"
        assert tools.kb_read_note("Norms")["rel_path"] == "Math/Norms.md"
    finally:
        tools.close()


def test_concept_handoff_attest_and_submit_start_a_real_explain_turn(tmp_path: Path) -> None:
    import hashlib as _hashlib
    import hmac as _hmac
    import time as _time

    import http.server
    import threading as _threading

    verdicts = ['{"intent": "other"}',
                '{"intent": "concept_explanation", "concept": "compact operator", "evidence": "compact operator"}']
    seen: list[dict[str, Any]] = []

    class Gateway(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append({"body": body, "class": self.headers.get("x-claude-code-request-class"),
                         "key": self.headers.get("x-api-key")})
            reply = json.dumps({"content": [{"type": "text", "text": verdicts.pop(0)}], "stop_reason": "end_turn"})
            data = reply.encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    gateway = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    gateway_thread = _threading.Thread(target=gateway.serve_forever, daemon=True)
    gateway_thread.start()
    config, _dump = _make(tmp_path, extra={
        "concept_classifier_url": f"http://127.0.0.1:{gateway.server_address[1]}/v1/messages",
    })
    transcript = next((tmp_path.resolve() / "claude" / "projects").glob("*/*.jsonl"))
    with transcript.open("a", encoding="utf-8") as handle:
        for record in (
            {"type": "user", "uuid": "u-9", "parentUuid": "a-1", "sessionId": _SID, "promptId": "p-9",
             "origin": {"kind": "human"},
             "message": {"role": "user", "content": "What exactly is a compact operator?"}},
            {"type": "assistant", "uuid": "a-9", "parentUuid": "u-9", "sessionId": _SID, "message": {
                "role": "assistant", "content": [{"type": "tool_use", "id": "tu-9", "input": {},
                                                  "name": "mcp__ConceptExplain__handoff_concept_question"}]}},
        ):
            handle.write(json.dumps(record) + "\n")
    transcripts, bundle = _bundles(config)
    key = (config.state_dir / "explain-hook.key").read_text().strip().encode()

    def envelope(**override: str) -> tuple[bytes, dict[str, str]]:
        fields = {"hook_event_name": "PreToolUse", "prompt_id": "p-9", "session_id": _SID,
                  "tool_name": "mcp__ConceptExplain__handoff_concept_question", "tool_use_id": "tu-9",
                  "transcript_path": str(transcript), **override}
        body = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()
        ts = str(int(_time.time()))
        sig = _hmac.new(key, ts.encode() + b"\n" + body, _hashlib.sha256).hexdigest()
        return body, {"X-Concept-Hook-Ts": ts, "X-Concept-Hook-Sig": sig, "Content-Type": "application/json"}

    async def attest(http: AsyncHTTPClient, base: str, **override: str) -> dict[str, Any]:
        body, headers = envelope(**override)
        resp = await http.fetch(base + "/api/explain/handoff/attest", method="POST", headers=headers, body=body,
                                raise_error=False)
        return json.loads(resp.body)

    async def exercise() -> None:
        async with _serve(config, (transcripts, bundle)) as (http, base):
            assert (await attest(http, base))["status"] == "disabled"
            code, _cfg = await _post(http, base + "/api/explain/config", {"concept_auto_handoff": True})
            assert code == 200
            # Negative controls: wrong prompt id or a different transcript path never mint a ticket.
            assert (await attest(http, base, prompt_id="p-other"))["status"] == "unverified"
            assert (await attest(http, base, transcript_path="/tmp/other.jsonl"))["code"] == "transcript_invalid_path"
            # The intent classifier keeps a non-concept answer in the session (first verdict: "other").
            rejected_ticket = (await attest(http, base))["ticket"]
            resp = await http.fetch(base + "/api/explain/handoff/concept", method="POST",
                                    headers={"Content-Type": "application/json"},
                                    body=json.dumps({"handoff_ticket": rejected_ticket}))
            assert json.loads(resp.body) == {"ok": False, "status": "rejected",
                                             "code": "intent_not_concept_explanation", "retry": False}
            assert seen[0]["class"] == "concept-auto-classifier" and seen[0]["key"] == "tok-from-settings"
            assert seen[0]["body"]["max_tokens"] == 256
            assert "What exactly is a compact operator?" in seen[0]["body"]["messages"][0]["content"]
            await asyncio.sleep(1.05)
            minted = await attest(http, base)
            assert minted["ok"] is True and minted["status"] == "attested" and len(minted["ticket"]) >= 16
            resp = await http.fetch(base + "/api/explain/handoff/concept", method="POST",
                                    headers={"Content-Type": "application/json"},
                                    body=json.dumps({"handoff_ticket": minted["ticket"]}))
            accepted = json.loads(resp.body)
            assert accepted["ok"] is True and accepted["status"] == "accepted"
            for _ in range(250):
                if bundle.engine.get_job(accepted["job_id"]).status != "running":
                    break
                await asyncio.sleep(0.02)
            job = bundle.engine.get_job(accepted["job_id"])
            assert job.status == "completed" and job.result.startswith("Answer: What exactly is a compact operator?")
            reuse = await http.fetch(base + "/api/explain/handoff/concept", method="POST",
                                     headers={"Content-Type": "application/json"},
                                     body=json.dumps({"handoff_ticket": minted["ticket"]}))
            assert json.loads(reuse.body)["status"] == "unverified"
            await asyncio.sleep(1.05)  # A byte-identical envelope within the same second is a replay.
            verdicts.append('{"intent": "concept_explanation", "concept": "compact operator", '
                            '"evidence": "compact operator"}')
            again = await attest(http, base)
            resp = await http.fetch(base + "/api/explain/handoff/concept", method="POST",
                                    headers={"Content-Type": "application/json"},
                                    body=json.dumps({"handoff_ticket": again["ticket"]}))
            assert json.loads(resp.body)["status"] == "duplicate"
        await bundle.runtime.close()

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()
        transcripts.close()
        gateway.shutdown()
        gateway.server_close()
        gateway_thread.join(5)


@pytest.mark.parametrize(("raw", "reason"), [
    ('{"intent": "concept_explanation", "concept": "norm", "evidence": "operator norm"}', "intent_accepted"),
    ('```json\n{"intent": "other"}\n```', "intent_wrapped_or_prose"),
    ('{"intent": "concept_explanation", "concept": "norm", "evidence": "not quoted"}', "intent_evidence_not_in_prompt"),
    ('{"intent": "concept_explanation", "concept": "norm", "evidence": "earlier"}', "intent_evidence_only_in_prior_context"),
    ('{"intent": "concept_explanation", "concept": "norm"}', "intent_missing_keys"),
    ('{"intent": "other", "x": 1}', "intent_unknown_keys"),
    ('{"intent": "other", "intent": "other"}', "intent_invalid_json"),
    ('[1]', "intent_not_object"),
    ('{"intent": "other"}', "intent_not_concept_explanation"),
])
def test_concept_intent_parser_requires_verbatim_evidence(raw: str, reason: str) -> None:
    from mpexplainer.concept_intent import parse_concept_intent

    decision = parse_concept_intent(raw, original_prompt="Explain the operator norm please",
                                    prior_context="as said earlier")
    assert decision.reason == reason and decision.accepted is (reason == "intent_accepted")


def test_concept_classifier_maps_transport_and_tool_use_to_classifier_error() -> None:
    from mpexplainer.concept_intent import ConceptIntentClassifier

    def down(url, headers, payload, timeout):
        raise RuntimeError("http_503")

    def tool_use(url, headers, payload, timeout):
        return {"content": [{"type": "tool_use", "name": "x"}], "stop_reason": "tool_use"}

    for post in (down, tool_use):
        classifier = ConceptIntentClassifier("http://127.0.0.1:9/v1/messages", model="m", token_fn=lambda: None,
                                             post=post)
        assert classifier.classify("What is a norm?") == ("classifier_error", "classifier_unavailable")


def test_session_stream_uses_the_legacy_unified_shape(tmp_path: Path) -> None:
    config, _dump = _make(tmp_path)
    transcripts, bundle = _bundles(config)

    async def exercise() -> None:
        async with _serve(config, (transcripts, bundle)) as (http, base):
            code, first = await _post(http, base + "/api/explain/ask", {"question": "First PROPOSE_NOTE PROPOSE_FIX"})
            assert code == 200 and first["ok"] is True
            code, second = await _post(http, base + "/api/explain/ask", {"question": "Second question"})
            code, _retry = await _post(http, base + "/api/explain/turn/retry",
                                       {"turn_id": second["turn_id"], "background": False})
            resp = await http.fetch(base + "/api/explain/session?eid=main", headers=_FETCH)
            stream = json.loads(resp.body)
            t1, t2 = first["turn_id"], second["turn_id"]
            roles = [(e["id"], e["role"]) for e in stream["events"]]
            note_ids = [e["id"] for e in stream["events"] if e["role"] == "note_proposal"]
            assert roles == [(f"{t1}:user", "user"), (f"{t1}:assistant", "assistant"),
                             (note_ids[0], "note_proposal"), (f"{t2}:user", "user"), (f"{t2}:assistant", "assistant")]
            assert stream["total"] == 5 and stream["native_turns_count"] == 2 and stream["meta"]["message_count"] == 5
            user1, asst1, note, _user2, asst2 = stream["events"]
            assert user1["request_snapshot"]["question"] == "First PROPOSE_NOTE PROPOSE_FIX"
            assert user1["request_snapshot"]["trigger_source"] == "webui" and user1["trigger"] == "webui"
            assert asst1["proposals"][0]["kind"] == "remediation_draft"
            assert asst1["proposals"][0]["payload"]["command"] == "re-check lemma 2"
            assert note["draft"]["versions"][0]["v"] == 1 and note["draft"]["active_v"] == 1
            assert note["draft"]["rel_path"] == "Math/Jensen.md" and note["turn_id"] == t1
            assert asst2["attempts_count"] == 2 and asst2["active_version"] == 2
            assert [m["version_num"] for m in asst2["attempts_meta"]] == [1, 2]
            assert asst2["blocks"][0]["text"] == "Answer: Second question" and asst2["text"] == "Answer: Second question"
            assert stream["runtime_state"]["model_alias"] == "opus" and "runtime" in stream
            # Switch the visible version back to attempt 1.
            code, switched = await _post(http, base + "/api/explain/turn/attempt", {"turn_id": t2, "version": 1})
            assert code == 200 and switched["switched"] is True
            stream = json.loads((await http.fetch(base + "/api/explain/session", headers=_FETCH)).body)
            assert stream["events"][-1]["active_version"] == 1
            # Search hits and around-paging follow the legacy contract.
            hits = json.loads((await http.fetch(base + "/api/explain/session?q=second", headers=_FETCH)).body)["hits"]
            assert {h["event_id"] for h in hits} >= {f"{t2}:user"} and all("snippet" in h for h in hits)
            page = json.loads((await http.fetch(base + f"/api/explain/session?limit=2&around={t1}:assistant",
                                                headers=_FETCH)).body)
            assert page["offset"] == 0 and len(page["events"]) == 2
            # Dismissing a note answers with the legacy meta and updated event.
            code, dismissed = await _post(http, base + "/api/explain/note/dismiss", {"event_id": note_ids[0]})
            assert code == 200 and dismissed["updated_event"]["dismissed"] is True and "meta" in dismissed
            # Note preview from a turn builds a legacy draft without a model call.
            code, preview = await _post(http, base + "/api/explain/note/preview", {"event_id": t2})
            assert code == 200 and preview["rel_path"].startswith("Notes/") and preview["active_v"] == 1
            assert "Second question" in preview["content"]
            code, bad = await _post(http, base + "/api/explain/note/preview", {"event_id": "missing-turn"})
            assert code == 400 and bad["error"] == "bad_request"
        await bundle.runtime.close()

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()
        transcripts.close()


def test_peer_reply_triggers_an_autonomous_follow_up_turn(tmp_path: Path) -> None:
    config, _dump = _make(tmp_path)
    transcripts, bundle = _bundles(config)
    statuses: list[dict[str, Any]] = []

    async def exercise() -> None:
        sub = bundle.engine.subscribe()
        async with _serve(config, (transcripts, bundle)) as (http, base):
            # The switch gates SendMessage: disabled by default, so the hook denies and nothing follows.
            code, off = await _post(http, base + "/api/explain/ask", {"question": f"ASK_PEER:{_SID}", "source_sid": _SID})
            assert code == 200 and off["result"] == "asked:deny"
            code, _cfg = await _post(http, base + "/api/explain/config", {"peer_inquiry_enabled": True})
            assert code == 200
            # Limits: a session not linked to the turn is refused even with the switch on.
            code, stranger = await _post(http, base + "/api/explain/ask",
                                         {"question": "ASK_PEER:stranger", "source_sid": _SID})
            assert stranger["result"] == "asked:deny"
            code, asked = await _post(http, base + "/api/explain/ask", {"question": f"ASK_PEER:{_SID}", "source_sid": _SID})
            assert code == 200 and asked["result"] == "asked:allow"
            for _ in range(250):
                if any(r.get("request_snapshot", {}).get("mode") == "peer_followup" for r in bundle._sessions["main"]):
                    break
                await asyncio.sleep(0.02)
            while True:
                try:
                    event = await asyncio.wait_for(sub.get(timeout=0.2), 1)
                except TimeoutError:
                    break
                if event.event == "explain_runtime_status":
                    statuses.append(event.data["status"])
            stream = json.loads((await http.fetch(base + "/api/explain/session", headers=_FETCH)).body)
            user, assistant = stream["events"][-2:]
            assert user["request_snapshot"]["mode"] == "peer_followup"
            assert user["request_snapshot"]["trigger_source"] == "peer_reply" and user["trigger"] == "peer_reply"
            assert assistant["text"] == "Follow-up: lemma confirmed" and assistant["status"] == "done"
            assert assistant["user_entry_uuid"] == "peer-u-1" and assistant["assistant_entry_uuid"] == "peer-a-1"
            assert stream["native_turns_count"] == 4
            assert bundle.runtime.status_snapshot()["waiting_peer"] == ""
        sub.close()
        await bundle.runtime.close()

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()
        transcripts.close()
    assert any(st.get("waiting_peer") == _SID and st.get("phase") == "waiting_peer" for st in statuses)


def test_claude_cli_is_pinned_leased_and_recycled_onto_upgrades(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib
    import shutil
    import subprocess
    from dataclasses import dataclass

    from mpexplainer import bundle as bundle_mod, composition

    @dataclass
    class _PinnedCopy:
        version: str
        binary: Path

    class _FakeReleaseLease:
        def __init__(self, source: str, root: Path, cwd: Path) -> None:
            self._source = Path(source)
            self._root = root / "versions"
            self._cwd = cwd
            self._leased_hash = ""
            self.current: _PinnedCopy | None = None

        def _probe_version(self) -> str:
            out = subprocess.check_output([str(self._source), "--version"], text=True, cwd=str(self._cwd))
            return out.strip().split()[0]

        def acquire(self) -> _PinnedCopy:
            raw = self._source.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()[:12]
            version = self._probe_version()
            dest = self._root / f"{version}-{digest}" / self._source.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self._source, dest)
            dest.chmod(0o755)
            self._leased_hash = digest
            self.current = _PinnedCopy(version=version, binary=dest)
            return self.current

        def source_upgraded(self) -> bool:
            if self.current is None:
                return False
            return hashlib.sha256(self._source.read_bytes()).hexdigest()[:12] != self._leased_hash

        def release(self) -> None:
            self.current = None
            self._leased_hash = ""

    real_build_runtime = composition.build_runtime
    monkeypatch.setattr(
        bundle_mod,
        "build_runtime",
        lambda *a, **kw: real_build_runtime(*a, **{**kw, "release_lease_factory": _FakeReleaseLease}),
    )

    config, dump = _make(tmp_path)
    source = tmp_path.resolve() / "bin" / "claude"
    # Default make_release_lease without a factory cleanly reports unavailable.
    assert composition.make_release_lease(str(source), config.state_dir / "explain-pinned", cwd=tmp_path) == (
        None,
        "release_lease_unavailable",
    )
    transcripts, bundle = _bundles(config)
    pins = config.state_dir / "explain-pinned" / "versions"

    async def exercise() -> None:
        async with _serve(config, (transcripts, bundle)) as (http, base):
            code, first = await _post(http, base + "/api/explain/ask", {"question": "one"})
            assert code == 200 and first["ok"] is True
            spawn = json.loads(dump.read_text().splitlines()[-1])
            assert Path(spawn["exe"]).parent.parent == pins and Path(spawn["exe"]).parent.name.startswith("2.1.300-")
            status = bundle.runtime.status_snapshot()
            assert status["binary_pinned"] is True and status["pinned_version"] == "2.1.300"
            assert status["pin_error"] == ""
            # Installing a new release restarts the idle runtime on it with --resume.
            source.write_text(source.read_text().replace('VERSION = "2.1.300"', 'VERSION = "2.1.301"'))
            code, second = await _post(http, base + "/api/explain/ask", {"question": "two"})
            assert code == 200 and second["ok"] is True
            spawn = json.loads(dump.read_text().splitlines()[-1])
            assert Path(spawn["exe"]).parent.name.startswith("2.1.301-")
            assert "--resume" in spawn["argv"]
            assert bundle.runtime.status_snapshot()["pinned_version"] == "2.1.301"
            # The supervisor's recycle call answers with the legacy shape and drops the lease.
            resp = await http.fetch(base + "/api/explain/runtime/recycle", method="POST",
                                    headers={"Content-Type": "application/json"},
                                    body=json.dumps({"wait_seconds": 1}), raise_error=False)
            body = json.loads(resp.body)
            assert resp.code == 200 and body["recycled"] is True and body["recycled_count"] == 1
            assert body["runtimes"][0]["recycled"] is True
            assert bundle.runtime.status_snapshot()["binary_pinned"] is False
        await bundle.runtime.close()

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()
        transcripts.close()


def test_pin_failure_falls_back_to_the_unpinned_source_visibly(tmp_path: Path) -> None:
    from mpexplainer.runtime import ClaudeExplainRuntime, ExplainRuntimeConfig

    class _PinError(RuntimeError):
        pass

    class _FailingLease:
        current = None

        def acquire(self):
            raise _PinError("pinned_version_mismatch")

        def source_upgraded(self) -> bool:
            return False

        def release(self) -> None:
            raise AssertionError("nothing was leased")

    config, dump = _make(tmp_path)
    source = tmp_path.resolve() / "bin" / "claude"
    cfg = ExplainRuntimeConfig(workspace_root=config.docs_root, cache_dir=config.cache_dir, claude_bin=str(source))
    runtime = ClaudeExplainRuntime(cfg, release_lease=_FailingLease(),
                                   env_overrides={"FAKE_DUMP": str(dump)})

    async def exercise() -> None:
        result = await runtime.run_turn("hello", timeout=20)
        assert result["ok"] is True
        await runtime.close()

    asyncio.run(exercise())
    spawn = json.loads(dump.read_text().splitlines()[-1])
    assert spawn["exe"] == str(source)
    status = runtime.status_snapshot()
    assert status["binary_pinned"] is False and status["pin_error"] == "pinned_version_mismatch"




def test_pre_tool_hook_allows_explain_tools_and_gates_external_lean(tmp_path: Path) -> None:
    from mpexplainer.runtime import ExplainRuntimeConfig, evaluate_pre_tool_hook

    cfg = ExplainRuntimeConfig(
        workspace_root=tmp_path,
        cache_dir=tmp_path / "cache",
        lean_auto="auto",
        external_mcp_allowlist={"compute": ("*",)},
    )
    always_allowed = (
        "mcp__ExplainTools__ws_read_pdf",
        "mcp__ExplainTools__read_explain_history",
        "mcp__ExplainTools__kb_search",
        "mcp__ExplainTools__kb_list_notes",
        "mcp__ExplainTools__kb_read_note",
        "mcp__ExplainTools__propose_note_draft",
        "mcp__ExplainTools__propose_remediation_draft",
    )
    for tool_name in always_allowed:
        res = evaluate_pre_tool_hook(tool_name, {}, config=cfg)
        assert res["permissionDecision"] == "allow", (tool_name, res)
    # Lean tools now live on the shared external compute MCP and respect lean_auto != "off".
    assert evaluate_pre_tool_hook("mcp__compute__lean_verify", {"code": ""}, config=cfg)["permissionDecision"] == "allow"
    assert evaluate_pre_tool_hook("mcp__compute__lean_goal", {"code": ""}, config=cfg)["permissionDecision"] == "allow"
    assert evaluate_pre_tool_hook("mcp__compute__compute_verify", {}, config=cfg)["permissionDecision"] == "allow"
    off_cfg = cfg.model_copy(update={"lean_auto": "off"})
    assert evaluate_pre_tool_hook("mcp__compute__lean_verify", {"code": ""}, config=off_cfg)["permissionDecision"] == "deny"
    assert evaluate_pre_tool_hook("mcp__compute__lean_goal", {"code": ""}, config=off_cfg)["permissionDecision"] == "deny"
    assert evaluate_pre_tool_hook("mcp__compute__compute_verify", {}, config=off_cfg)["permissionDecision"] == "allow"
    # Removed ExplainTools lean tools stay denied (fail-closed)
    assert evaluate_pre_tool_hook("mcp__ExplainTools__lean_verify", {"code": ""}, config=cfg)["permissionDecision"] == "deny"
    # 8th ExplainTools tool: read_source_transcript gated on allowed_transcript_sids
    assert evaluate_pre_tool_hook(
        "mcp__ExplainTools__read_source_transcript", {"sid": _SID}, config=cfg,
        allowed_transcript_sids=frozenset({_SID}),
    )["permissionDecision"] == "allow"
    assert evaluate_pre_tool_hook(
        "mcp__ExplainTools__read_source_transcript", {"sid": _SID}, config=cfg,
    )["permissionDecision"] == "deny"
    # Negative control: unknown MCP tool stays denied (fail-closed)
    assert evaluate_pre_tool_hook("mcp__ExplainTools__unknown_mutator", {}, config=cfg)["permissionDecision"] == "deny"


def test_stream_ids_event_context_delete_ws_envelope_jobs_compact_retry_and_approve(tmp_path: Path) -> None:
    import base64
    from tornado.httpclient import HTTPRequest
    from tornado.websocket import websocket_connect

    vault_dir = tmp_path.resolve() / "KnowledgeVault"
    (vault_dir / "Vault" / "Math").mkdir(parents=True)
    config, dump = _make(tmp_path)
    config.bundle_settings["knowledge"] = {"vault_dir": str(vault_dir)}
    (config.docs_root / "paper.tex").write_text("\\section{Proof}\n", encoding="utf-8")
    # Check hook key fallback + derived concept classifier URL when unset
    assert config.bundle_settings["explainer"].get("concept_classifier_url") is None
    transcripts, bundle = _bundles(config)
    assert bundle._concept_classifier is not None
    assert bundle._concept_classifier._url == "http://127.0.0.1:9/fake/v1/messages"

    mcp_sync_events: list[bool] = []
    bundle.set_knowledge_mcp_listener(mcp_sync_events.append)
    assert mcp_sync_events == [False]

    png_bytes = b"\x89PNG\r\n\x1a\nfake-image-bytes"
    png_b64 = base64.b64encode(png_bytes).decode("ascii")

    async def exercise() -> None:
        async with _serve(config, (transcripts, bundle)) as (http, base):
            ws_url = base.replace("http://", "ws://", 1) + "/ws/explain"
            origin = next(iter(config.allowed_origins))
            ws = await websocket_connect(HTTPRequest(ws_url, headers={"Origin": origin}))
            try:
                # 1. /ws/explain first frame is explain_stream_refresh (reason=watch_sync) with flat fields
                first = json.loads(await asyncio.wait_for(ws.read_message(), 5))
                assert first["type"] == "explain_stream_refresh" and first["reason"] == "watch_sync"
                assert "data" not in first and first["refresh_required"] is True
                rt_init = json.loads(await asyncio.wait_for(ws.read_message(), 5))
                assert rt_init["type"] == "explain_runtime_status"
                assert "activities" in rt_init["status"] and "live_blocks" in rt_init["status"]
                assert "context_tokens" in rt_init["status"] and "phase_label" in rt_init["status"]

                # 2. main_route alias ("reasoning" -> "opus") and knowledge_mcp listener sync
                code, cfg_res = await _post(http, base + "/api/explain/config",
                                            {"main_route": "reasoning", "knowledge_mcp": True})
                assert code == 200 and cfg_res["model_alias"] == "opus" and cfg_res["knowledge_mcp"] is True
                assert mcp_sync_events[-1] is True

                # 3. Ask with image + preview_ref; verify flattened WS delta & job frames and GET /api/explain/job?eid=main
                code, asked = await _post(http, base + "/api/explain/ask", {
                    "question": "Check image and paper",
                    "preview_ref": {"kind": "workspace_file", "rel_path": "paper.tex"},
                    "images": [{"data": f"data:image/png;base64,{png_b64}", "media_type": "image/png"}],
                })
                assert code == 200 and asked["ok"] is True
                assert asked["job"]["job_id"] == asked["attempt_id"]
                assert asked["job"]["eid"] == "main" and asked["job"]["cancellable"] is False

                ws_frames: list[dict[str, Any]] = []
                for _ in range(30):
                    try:
                        raw = await asyncio.wait_for(ws.read_message(), timeout=0.3)
                    except TimeoutError:
                        break
                    if raw:
                        ws_frames.append(json.loads(raw))
                deltas = [f for f in ws_frames if f.get("type") == "explain_live_delta"]
                assert deltas and "blocks" in deltas[0] and "eid" in deltas[0] and "data" not in deltas[0]
                jobs_ws = [f for f in ws_frames if f.get("type") == "explain_job"]
                assert any(f.get("job_id") == asked["attempt_id"] and f.get("eid") == "main" for f in jobs_ws)

                job_list = json.loads((await http.fetch(base + "/api/explain/job?eid=main", headers=_FETCH)).body)
                assert any(j["job_id"] == asked["attempt_id"] and "cancellable" in j for j in job_list["jobs"])
                empty_list = json.loads((await http.fetch(base + "/api/explain/job?eid=other", headers=_FETCH)).body)
                assert empty_list["jobs"] == []

                # 4. /api/explain/event/context accepts stream IDs (<turn_id>:assistant) and returns event_ids
                tid = asked["turn_id"]
                code, excl = await _post(http, base + "/api/explain/event/context", {
                    "event_id": f"{tid}:assistant", "excluded": True,
                })
                assert code == 200 and excl["turn_id"] == tid and excl["excluded"] is True
                assert excl["event_ids"] == [f"{tid}:user", f"{tid}:assistant"]
                code, unexcl = await _post(http, base + "/api/explain/event/context", {
                    "event_id": f"{tid}:user", "excluded": False,
                })
                assert code == 200 and unexcl["excluded"] is False

                # 5. /api/explain/event/delete rejects succeeded turn (400), accepts failed turn with :assistant suffix
                code, del_ok = await _post(http, base + "/api/explain/event/delete", {"event_id": f"{tid}:assistant"})
                assert code == 400
                code, failed = await _post(http, base + "/api/explain/ask", {"question": "FAIL_AFTER_PROPOSAL"})
                assert failed["ok"] is False
                ftid = failed["turn_id"]
                code, del_fail = await _post(http, base + "/api/explain/event/delete", {"event_id": f"{ftid}:assistant"})
                assert code == 200 and del_fail["turn_id"] == ftid and f"{ftid}:assistant" in del_fail["event_ids"]

                # 6. Retry preserves images & preview_ref, and fails closed (409) when the image asset is removed
                code, retry_ok = await _post(http, base + "/api/explain/turn/retry",
                                             {"turn_id": f"{tid}:assistant", "background": False})
                assert code == 200 and retry_ok["ok"] is True
                saved_fname = bundle._sessions["main"][0]["images"][0]["filename"]
                (config.state_dir / "explainer-assets" / saved_fname).unlink()
                code, retry_missing = await _post(http, base + "/api/explain/turn/retry",
                                                  {"turn_id": tid, "background": False})
                assert code == 409 and retry_missing["error"] == "missing_asset"

                # 7. Native /compact passes through directly without wrapping in Prior turns / Question:
                code, compacted = await _post(http, base + "/api/explain/ask", {"question": "/compact focus on proofs"})
                assert code == 200 and compacted["ok"] is True
                assert compacted["result"] == "Answer: /compact focus on proofs"

                # 8. /api/explain/note/approve copies referenced ![[Assets/...]] and updates an existing note
                asset_name = "diagram_test.png"
                (config.state_dir / "explainer-assets" / asset_name).write_bytes(png_bytes)
                code, app1 = await _post(http, base + "/api/explain/note/approve", {
                    "rel_path": "Math/UpdatedNote.md",
                    "content": f"# First\n![[Assets/{asset_name}]]",
                })
                assert code == 200 and app1["ok"] is True
                assert (vault_dir / "Vault" / "Assets" / asset_name).read_bytes() == png_bytes
                # Second approval to the same rel_path updates in place (not 409)
                code, app2 = await _post(http, base + "/api/explain/note/approve", {
                    "rel_path": "Math/UpdatedNote.md",
                    "content": "# Second revision\nUpdated body.",
                })
                assert code == 200 and app2["ok"] is True
                assert "Second revision" in (vault_dir / "Vault" / "Math" / "UpdatedNote.md").read_text()
            finally:
                ws.close()
                if getattr(ws, "stream", None) is not None:
                    ws.stream.close()
                await asyncio.sleep(0.02)
        await bundle.runtime.close()

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()
        transcripts.close()


def test_icloud_prefetch_hook_injects_additional_context(tmp_path: Path) -> None:
    from mpexplainer.runtime import ClaudeExplainRuntime, ExplainRuntimeConfig

    ws = tmp_path / "docs"
    ws.mkdir()
    (ws / "paper.tex").write_text("hello", encoding="utf-8")
    calls: list[tuple[str, str]] = []

    def fake_materializer(tool: str, path: str, inp: dict[str, Any]) -> dict[str, str]:
        calls.append((tool, path))
        return {"additionalContext": "Fetched paper.tex from iCloud"}

    cfg = ExplainRuntimeConfig(workspace_root=ws, cache_dir=tmp_path / "cache")
    rt = ClaudeExplainRuntime(cfg, icloud_materializer=fake_materializer)
    out = _run_icloud_hook(rt, "Read", {"file_path": str(ws / "paper.tex")})
    assert calls == [("Read", str((ws / "paper.tex").resolve()))]
    assert out["permissionDecision"] == "allow" and out["additionalContext"] == "Fetched paper.tex from iCloud"


def _run_icloud_hook(runtime, tool, tool_input):
    frames = []

    async def capture_write(frame):
        frames.append(frame)

    runtime._write_frame = capture_write
    asyncio.run(runtime._respond_hook("prefetch", {"tool_name": tool, "tool_input": tool_input}))
    (frame,) = frames
    assert frame["response"]["request_id"] == "prefetch"
    return frame["response"]["response"]["hookSpecificOutput"]


def test_icloud_fetcher_read_records_activity_and_logs_download(tmp_path, capsys):
    from types import SimpleNamespace

    from mpcore.fs import SF_DATALESS
    from mpdocuments.icloud import ICloudFetcher, format_hook_context
    from mpexplainer.runtime import ClaudeExplainRuntime, ExplainRuntimeConfig

    path = tmp_path / "paper.tex"
    path.touch()
    calls = []
    events = []

    def fake_fetch(target):
        calls.append(target)
        return 0.5, 1024

    fetcher = ICloudFetcher(
        stat_fn=lambda _: SimpleNamespace(st_mode=stat.S_IFREG, st_size=1024, st_flags=SF_DATALESS),
        fetch_fn=fake_fetch, initializer=None,
    )
    cfg = ExplainRuntimeConfig(workspace_root=tmp_path, cache_dir=tmp_path / "cache")
    runtime = ClaudeExplainRuntime(cfg, icloud_materializer=fetcher, icloud_context_formatter=format_hook_context,
                                   on_event=events.append)
    try:
        result = _run_icloud_hook(runtime, "Read", {"file_path": "paper.tex"})
    finally:
        fetcher.close()
    assert calls == [str(path.resolve())]
    assert result["permissionDecision"] == "allow" and "additionalContext" not in result
    rows = [event["status"]["activities"][-1] for event in events]
    assert [(row["label"], row["detail"], row["status"]) for row in rows] == [
        ("从 iCloud 拉取 paper.tex", "按需下载中…", "running"),
        ("从 iCloud 拉取 paper.tex", "1.0 KB · 0.5s", "done"),
    ]
    assert rows[0]["id"] == rows[1]["id"]
    assert "讲解自动拉取 iCloud Read: 1 个文件 1024 字节 0.5s" in capsys.readouterr().out


def test_icloud_fetcher_grep_forwards_filters_and_formats_budget_warning(tmp_path):
    from mpdocuments.icloud import format_hook_context
    from mpexplainer.runtime import ClaudeExplainRuntime, ExplainRuntimeConfig

    directory = tmp_path / "sources"
    directory.mkdir()
    (directory / "paper.tex").touch()
    (directory / "credential.sqlite3").touch()
    calls = []

    class Fetcher:
        def dataless(self, path):
            pytest.fail(f"Directory prefetch should not check single-file state: {path}")

        def materialize_for_tool(self, tool, path, **kwargs):
            calls.append((tool, path, kwargs))
            return {"over_budget": True}

    cfg = ExplainRuntimeConfig(workspace_root=tmp_path, cache_dir=tmp_path / "cache")
    runtime = ClaudeExplainRuntime(cfg, icloud_materializer=Fetcher(), icloud_context_formatter=format_hook_context)
    result = _run_icloud_hook(runtime, "Grep", {"path": "sources", "glob": " *.tex ", "type": " latex "})
    (tool, path, kwargs), = calls
    assert tool == "Grep" and path == str(directory.resolve())
    skip = kwargs.pop("skip_rel")
    assert kwargs == {"base_root": str(tmp_path.resolve()), "glob_pattern": "*.tex", "file_type": "latex", "timeout": 40.0}
    assert skip("sources/credential.sqlite3") and skip("sources/.npmrc") and not skip("sources/paper.tex")
    assert result["permissionDecision"] == "allow"
    assert result["additionalContext"] == format_hook_context({"over_budget": True}, path)
    assert runtime.status_snapshot()["activities"] == []


def test_icloud_prefetch_skips_local_sensitive_and_outside_targets(tmp_path):
    from mpexplainer.runtime import ClaudeExplainRuntime, ExplainRuntimeConfig

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "local.tex").touch()
    (root / ".npmrc").touch()
    outside = tmp_path / "outside.tex"
    outside.touch()
    (root / "alias.tex").symlink_to(outside)
    (root / "config.txt").symlink_to(root / ".npmrc")
    probed = []

    class Fetcher:
        def dataless(self, path):
            probed.append(path)
            return False

        def materialize_for_tool(self, *args, **kwargs):
            pytest.fail("Local, sensitive, and out-of-workspace paths must not be materialized")

    cfg = ExplainRuntimeConfig(workspace_root=root, cache_dir=tmp_path / "cache")
    runtime = ClaudeExplainRuntime(cfg, icloud_materializer=Fetcher())
    for name, decision in [("local.tex", "allow"), (".npmrc", "deny"), ("config.txt", "deny"),
                           (str(outside), "deny"), ("alias.tex", "deny")]:
        result = _run_icloud_hook(runtime, "Read", {"file_path": name})
        assert result["permissionDecision"] == decision and "additionalContext" not in result
    assert probed == [str((root / "local.tex").resolve())]
    assert runtime.status_snapshot()["activities"] == []


def test_icloud_prefetch_timeout_keeps_read_allowed(tmp_path, monkeypatch):
    from mpdocuments.icloud import format_hook_context
    from mpexplainer import runtime as runtime_mod

    (tmp_path / "paper.tex").touch()
    deadlines = []

    async def expire(awaitable, timeout):
        deadlines.append(timeout)
        awaitable.close()
        raise TimeoutError

    monkeypatch.setattr(runtime_mod.asyncio, "wait_for", expire)
    cfg = runtime_mod.ExplainRuntimeConfig(workspace_root=tmp_path, cache_dir=tmp_path / "cache")
    runtime = runtime_mod.ClaudeExplainRuntime(cfg, icloud_materializer=lambda *_: {},
                                              icloud_context_formatter=format_hook_context)
    result = _run_icloud_hook(runtime, "Read", {"file_path": "paper.tex"})
    assert deadlines == [43.0]
    assert result["permissionDecision"] == "allow"
    assert result["additionalContext"] == "注意：自动从 iCloud 拉取 `paper.tex` 失败：iCloud 下载超时（>40s）"
    (row,) = runtime.status_snapshot()["activities"]
    assert row["status"] == "error" and row["detail"] == "iCloud 下载超时（>40s）"
