"""W4a regression tests for audited Explainer backend defects (S-03..S-08, S-11, S-12, S-17, S-38, S-41)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
from typing import Any

import pytest
from tornado.httpclient import AsyncHTTPClient, HTTPRequest
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
from tornado.websocket import websocket_connect

from mpcore.watch import SseParser
from mpexplainer.bundle import ExplainerBundle
from mpexplainer.engine import ExplainerEngine
from mpexplainer.lean_snippet import LeanSnippetVerifier
from mpexplainer.native_jsonl import latest_context_tokens, project_native_jsonl, session_jsonl_path
from mpexplainer.runtime import (
    ClaudeExplainRuntime,
    ExplainRuntimeConfig,
    _is_sensitive_path,
    build_explain_cli_argv,
    evaluate_pre_tool_hook,
)
from mpexplainer.stream import project_stream
from mptranscripts.bundle import TranscriptsBundle
from mptranscripts.sessions import encode_project_dir
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig

_FETCH = {"Sec-Fetch-Site": "same-origin"}
_JSON = {**_FETCH, "Content-Type": "application/json"}
_SID_A = "11111111-2222-4333-8444-555555555555"
_SID_B = "22222222-3333-4444-8555-666666666666"
_SID_EXPLAIN = "33333333-4444-4555-8666-777777777777"


class _Config(WorkspaceConfig):
    bundle_settings: dict[str, Any] = {}


_STUB_CLAUDE = r'''
import json, os, sys, time
if "--version" in sys.argv[1:]:
    print("2.1.320 (Claude Code)")
    sys.exit(0)

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

argv = sys.argv[1:]
session_id = "stub-sid"
for i, arg in enumerate(argv):
    if arg in ("--session-id", "--resume") and i + 1 < len(argv):
        session_id = argv[i + 1]
with open(os.environ["STUB_DUMP"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"kind": "spawn", "argv": argv, "exe": sys.argv[0]}) + "\n")

turn_seq = 0
for raw in sys.stdin:
    frame = json.loads(raw)
    if frame.get("type") == "control_request":
        req = frame["request"]
        emit({"type": "control_response", "response": {"subtype": "success", "request_id": frame["request_id"], "response": {}}})
        if req.get("subtype") == "initialize":
            emit({"type": "system", "subtype": "init", "session_id": session_id, "model": "stub-opus"})
        elif req.get("subtype") == "interrupt":
            with open(os.environ["STUB_DUMP"], "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"kind": "interrupt", "session_id": session_id}) + "\n")
            emit({"type": "result", "subtype": "interrupted", "is_error": True, "result": "interrupted", "session_id": session_id})
        continue
    if frame.get("type") != "user":
        continue
    turn_seq += 1
    content = frame["message"]["content"]
    text = content if isinstance(content, str) else " ".join(b.get("text", "") for b in content if b.get("type") == "text")
    with open(os.environ["STUB_DUMP"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"kind": "prompt", "session_id": session_id, "text": text}) + "\n")
    if "SLOW_TURN" in text:
        time.sleep(0.45)
    import uuid as _uuid
    tag = _uuid.uuid4().hex[:8]
    u_uid = f"u-{session_id[:6]}-{turn_seq}-{tag}"
    a_uid = f"a-{session_id[:6]}-{turn_seq}-{tag}"
    emit({"type": "user", "isReplay": True, "uuid": u_uid, "message": {"role": "user", "content": text}})
    manual_compact = text == "/compact"
    cb_uid = f"cb-{turn_seq}-{tag}"
    if "EMIT_COMPACT" in text or manual_compact:
        emit({"type": "system", "subtype": "status", "status": "compacting"})
        emit({"type": "system", "subtype": "compact_boundary", "uuid": cb_uid,
              "compact_metadata": {"trigger": "manual" if manual_compact else "auto"}})
        if manual_compact:
            time.sleep(0.15)
    emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}})
    reply = "Reply: " + text.rsplit("Question: ", 1)[-1]
    emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": reply}}})
    emit({"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}})
    emit({"type": "assistant", "uuid": a_uid, "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]}})
    # Persist a matching native JSONL log under CLAUDE_CONFIG_DIR/projects/<encoded-cwd>/<sid>.jsonl
    cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if cfg_dir:
        import re
        enc = re.sub(r"[^a-zA-Z0-9]", "-", os.path.realpath(os.getcwd()))[:200]
        pdir = os.path.join(cfg_dir, "projects", enc)
        os.makedirs(pdir, exist_ok=True)
        jpath = os.path.join(pdir, f"{session_id}.jsonl")
        prev = None
        if os.path.isfile(jpath):
            with open(jpath, "r", encoding="utf-8") as existing:
                for line in existing:
                    if line.strip():
                        obj = json.loads(line)
                        if obj.get("uuid"):
                            prev = obj["uuid"]
        with open(jpath, "a", encoding="utf-8") as jf:
            if "EMIT_COMPACT" in text:
                jf.write(json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": cb_uid,
                                     "parentUuid": None, "logicalParentUuid": prev, "sessionId": session_id}) + "\n")
                prev = cb_uid
            jf.write(json.dumps({"type": "user", "uuid": u_uid, "parentUuid": prev, "sessionId": session_id,
                                 "message": {"role": "user", "content": text}}) + "\n")
            jf.write(json.dumps({"type": "assistant", "uuid": a_uid, "parentUuid": u_uid, "sessionId": session_id,
                                 "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]}}) + "\n")
            if manual_compact:
                jf.write(json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": cb_uid,
                                     "parentUuid": None, "logicalParentUuid": a_uid, "sessionId": session_id}) + "\n")
    emit({"type": "result", "subtype": "success", "is_error": False, "result": reply, "session_id": session_id})
'''


def _make_stub_env(tmp_path: Path, *, pin_binary: bool = False) -> tuple[_Config, Path, Path]:
    tmp = tmp_path.resolve()
    for d in ("docs", "state", "cache", "bin", "claude"):
        (tmp / d).mkdir(exist_ok=True)
    cli = tmp / "bin" / "claude"
    cli.write_text(f"#!{sys.executable}\n" + _STUB_CLAUDE, encoding="utf-8")
    cli.chmod(0o755)
    dump = tmp / "dump.jsonl"
    config = _Config(
        docs_root=tmp / "docs",
        state_dir=tmp / "state",
        cache_dir=tmp / "cache",
        tmux_socket=f"mp-w4a-{tmp.name}",
        bundle_settings={
            "explainer": {
                "claude_bin": str(cli),
                "pin_binary": pin_binary,
                "env": {"STUB_DUMP": str(dump)},
                "turn_timeout_s": 15,
            },
            "transcripts": {"claude_config_dir": str(tmp / "claude")},
        },
    )
    return config, dump, cli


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
    resp = await http.fetch(url, method="POST", headers=_JSON, body=json.dumps(body), raise_error=False, request_timeout=20)
    return resp.code, json.loads(resp.body or b"{}")


# ── S-03 ────────────────────────────────────────────────────────────────────


def test_s03_no_prompt_duplication_fork_retry_restart_resume_and_compact_before(tmp_path: Path) -> None:
    """S-03: Turn 2 on live reused runtime sends only the new question; retry forks; restart resumes; compact_before=True."""
    config, dump, _cli = _make_stub_env(tmp_path, pin_binary=False)
    transcripts = TranscriptsBundle.from_workspace_config(config)
    bundle = ExplainerBundle.from_workspace_config(config, transcript_port=transcripts.store)

    async def phase1() -> tuple[str, str]:
        async with _serve(config, (transcripts, bundle)) as (http, base):
            code1, r1 = await _post(http, base + "/api/explain/ask", {"question": "FIRST_UNIQUE_Q"})
            assert code1 == 200 and r1["ok"] is True
            code2, r2 = await _post(http, base + "/api/explain/ask", {"question": "SECOND_UNIQUE_Q EMIT_COMPACT"})
            assert code2 == 200 and r2["ok"] is True
            # Retry turn 2 -> should resume + --fork-session + --resume-session-at turn 1's assistant_uuid.
            code3, r3 = await _post(http, base + "/api/explain/turn/retry", {"turn_id": r2["turn_id"], "background": False})
            assert code3 == 200 and r3["ok"] is True
            sess = json.loads((await http.fetch(base + "/api/explain/session", headers=_FETCH)).body)
            asst_events = [e for e in sess["events"] if e["role"] == "assistant"]
            assert any(e["compact_before"] is True for e in asst_events)
            return r1["session_id"], r2["turn_id"]

    try:
        sid1, _t2 = asyncio.run(phase1())
    finally:
        bundle.close()
        transcripts.close()

    rows = [json.loads(line) for line in dump.read_text().splitlines() if line.strip()]
    prompts = [r for r in rows if r["kind"] == "prompt"]
    spawns = [r for r in rows if r["kind"] == "spawn"]
    # Turn 2 on reused live runtime must NOT duplicate Turn 1 Q/A text.
    assert "FIRST_UNIQUE_Q" in prompts[0]["text"]
    assert "FIRST_UNIQUE_Q" not in prompts[1]["text"]
    assert "Prior included explanation turns" not in prompts[1]["text"]
    # Retry spawn must pass --resume, --fork-session, and --resume-session-at.
    retry_argv = spawns[-1]["argv"]
    assert "--resume" in retry_argv
    assert "--fork-session" in retry_argv
    assert "--resume-session-at" in retry_argv
    assert "FIRST_UNIQUE_Q" not in prompts[2]["text"]

    # Restart server on same state_dir -> turn 3 must resume persisted native session without prior Q/A replay.
    transcripts2 = TranscriptsBundle.from_workspace_config(config)
    bundle2 = ExplainerBundle.from_workspace_config(config, transcript_port=transcripts2.store)
    try:
        async def phase2() -> None:
            async with _serve(config, (transcripts2, bundle2)) as (http, base):
                code, r = await _post(http, base + "/api/explain/ask", {"question": "THIRD_AFTER_RESTART"})
                assert code == 200 and r["ok"] is True

        asyncio.run(phase2())
    finally:
        bundle2.close()
        transcripts2.close()

    rows_after = [json.loads(line) for line in dump.read_text().splitlines() if line.strip()]
    last_spawn = [r for r in rows_after if r["kind"] == "spawn"][-1]
    last_prompt = [r for r in rows_after if r["kind"] == "prompt"][-1]
    assert "--resume" in last_spawn["argv"]
    assert "Prior included explanation turns" not in last_prompt["text"]

    # Verify project_native_jsonl projects compact_before=True from the native JSONL log.
    jpath = session_jsonl_path(tmp_path.resolve() / "claude" / "projects", config.cache_dir / "explain-cwd", sid1)
    proj = project_native_jsonl(jpath)
    assert len(proj["turns"]) >= 2
    assert proj["turns"][1]["compact_before"] is True


@pytest.mark.parametrize(("eid", "question", "trigger"), [
    ("main", "/compact", "manual"), ("compute", "EMIT_COMPACT", "auto"),
])
def test_completed_compaction_streams_over_ws_and_sse_and_reloads_once(
    tmp_path: Path, eid: str, question: str, trigger: str,
) -> None:
    config, _, _ = _make_stub_env(tmp_path)
    transcripts = TranscriptsBundle.from_workspace_config(config)
    bundle = ExplainerBundle.from_workspace_config(config, transcript_port=transcripts.store)

    async def exercise() -> None:
        async with _serve(config, (transcripts, bundle)) as (http, base):
            ws_url = base.replace("http://", "ws://", 1) + "/ws/explain"
            ws = await websocket_connect(HTTPRequest(ws_url, headers={"Origin": next(iter(config.allowed_origins))}))
            parser, queue = SseParser(), asyncio.Queue()

            def receive(chunk: bytes) -> None:
                for event in parser.feed(chunk):
                    queue.put_nowait(json.loads(event.data))

            sse = http.fetch(HTTPRequest(base + "/api/explain/watch", headers=_FETCH, streaming_callback=receive,
                                         request_timeout=5), raise_error=False)
            session = f"{base}/api/explain/session?eid={eid}"
            try:
                await asyncio.wait_for(queue.get(), 2)
                code, _ = await _post(http, base + "/api/explain/ask", {"eid": eid, "question": "first", "turn_id": "first"})
                assert code == 200
                ask = asyncio.create_task(_post(http, base + "/api/explain/ask", {
                    "eid": eid, "question": question, "turn_id": "second",
                }))
                async with asyncio.timeout(5):
                    while (event := json.loads(await ws.read_message()))["type"] != "explain_compact":
                        pass
                    while (sse_event := await queue.get())["type"] != "explain_compact":
                        pass
                assert event["eid"] == eid and event["anchor_turn_id"] == "second"
                assert event["after_turn"] == (trigger == "manual")
                assert event["metadata"]["trigger"] == trigger
                assert event["boundary"] == sse_event["boundary"]
                code, result = await ask
                assert code == 200 and result["ok"]
                page = json.loads((await http.fetch(session, headers=_FETCH)).body)
                boundary = event["boundary"]["id"]
                expected = ["first:user", "first:assistant", "second:user", "second:assistant"]
                expected.insert(4 if trigger == "manual" else 2, boundary)
                assert [row["id"] for row in page["events"]] == expected
            finally:
                sse.cancel()
                ws.close()

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()
        transcripts.close()


def test_p0_11_ask_hits_fast_path_resume_after_restart_with_failed_excluded_and_compact_turns(tmp_path: Path) -> None:
    """P0-11 (S-03): ask passes before_turn_id=None so fast-path resume avoids re-materialization after restart, while retry passes before_turn_id."""
    config, _dump, _cli = _make_stub_env(tmp_path, pin_binary=False)
    transcripts = TranscriptsBundle.from_workspace_config(config)
    bundle = ExplainerBundle.from_workspace_config(config, transcript_port=transcripts.store)
    try:
        sid = _SID_A
        sess_root = bundle._sess_root_path()
        explain_cwd = bundle._explain_cwd_real()
        jpath = Path(session_jsonl_path(sess_root, explain_cwd, sid))
        jpath.parent.mkdir(parents=True, exist_ok=True)
        jpath.write_text(
            "".join(
                json.dumps(row) + "\n"
                for row in [
                    {"type": "user", "uuid": "u1", "parentUuid": None, "sessionId": sid,
                     "message": {"role": "user", "content": "Turn 1"}},
                    {"type": "assistant", "uuid": "a1", "parentUuid": "u1", "sessionId": sid,
                     "message": {"role": "assistant", "content": [{"type": "text", "text": "Answer 1"}]}},
                    {"type": "system", "subtype": "compact_boundary", "uuid": "cb1", "parentUuid": None,
                     "logicalParentUuid": "a1", "sessionId": sid},
                    {"type": "user", "uuid": "sum1", "parentUuid": "cb1", "isCompactSummary": True, "sessionId": sid,
                     "message": {"role": "user", "content": "Summary"}},
                    {"type": "user", "uuid": "u3", "parentUuid": "sum1", "sessionId": sid,
                     "message": {"role": "user", "content": "Turn 3 after compact"}},
                    {"type": "assistant", "uuid": "a3", "parentUuid": "u3", "sessionId": sid,
                     "message": {"role": "assistant", "content": [{"type": "text", "text": "Answer 3"}]}},
                ]
            ),
            encoding="utf-8",
        )
        # History includes: completed turn 1, failed turn 2, excluded turn 2b, completed post-compact turn 3,
        # plus the newly-appended pending turn 4 for `ask`.
        t1 = {
            "turn_id": "t1", "seq": 1, "status": "completed", "active_attempt_id": "att1",
            "attempts": [{"attempt_id": "att1", "status": "completed", "session_id": sid,
                          "user_entry_uuid": "u1", "assistant_entry_uuid": "a1"}],
        }
        t2_failed = {
            "turn_id": "t2-fail", "seq": 2, "status": "failed", "active_attempt_id": "att2",
            "attempts": [{"attempt_id": "att2", "status": "failed", "session_id": sid}],
        }
        t2_excl = {
            "turn_id": "t2-excl", "seq": 3, "status": "completed", "active_attempt_id": "att2e",
            "attempts": [{"attempt_id": "att2e", "status": "completed", "session_id": sid,
                          "user_entry_uuid": "ux", "assistant_entry_uuid": "ax"}],
        }
        t3_compact = {
            "turn_id": "t3", "seq": 4, "status": "completed", "active_attempt_id": "att3",
            "attempts": [{"attempt_id": "att3", "status": "completed", "session_id": sid,
                          "user_entry_uuid": "u3", "assistant_entry_uuid": "a3", "compact_before": True}],
        }
        t4_running = {
            "turn_id": "t4", "seq": 5, "status": "running", "active_attempt_id": "att4",
            "attempts": [{"attempt_id": "att4", "status": "running"}],
        }
        bundle._sessions["main"] = [t1, t2_failed, t2_excl, t3_compact, t4_running]
        bundle._excluded_turns["main"] = {"t2-excl"}
        # Persisted runtime_state after restart: active_session_id already matches desired chain [t1, t3].
        bundle._runtime_state["main"] = {
            "active_session_id": sid,
            "context_turns": [["t1", "att1"], ["t3", "att3"]],
            "context_dirty": False,
        }
        bundle._runtime_session_key = None  # Simulate cold post-restart / post-idle-reaper state.

        before_files = set(jpath.parent.glob("*.jsonl"))
        plan_ask = bundle._plan_turn_session("main", kind="ask", turn_id="t4")
        after_files = set(jpath.parent.glob("*.jsonl"))

        # Fast-path resume hits: reuses original sid directly with ZERO newly materialized JSONL files!
        assert plan_ask["resume"] is True
        assert plan_ask["session_id"] == sid
        assert plan_ask["fork_session"] is False
        assert plan_ask["include_prior"] is False
        assert plan_ask["context_turns"] == [["t1", "att1"], ["t3", "att3"]]
        assert after_files == before_files

        # Retry on t3 MUST still pass before_turn_id="t3" (excluding t3 itself, keeping only t1).
        plan_retry = bundle._plan_turn_session("main", kind="retry", turn_id="t3")
        assert plan_retry["resume"] is True
        assert plan_retry["context_turns"] == [["t1", "att1"]]
        assert plan_retry["session_id"] != sid or plan_retry["fork_session"] is True
    finally:
        bundle.close()
        transcripts.close()


def _usage_node(uid: str, parent: str | None, tokens: int, **fields: Any) -> dict[str, Any]:
    return {
        "type": "assistant", "uuid": uid, "parentUuid": parent,
        "message": {"usage": {"input_tokens": tokens, "cache_read_input_tokens": 7,
                              "cache_creation_input_tokens": 3, "output_tokens": 999}},
        **fields,
    }


def test_latest_context_tokens_follow_active_chain_and_resume_anchor(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    rows = [
        _usage_node("pruned-assistant", None, 30),
        _usage_node("old-assistant", None, 50),
        {"type": "last-prompt", "leafUuid": "old-assistant"},
        _usage_node("side-assistant", "old-assistant", 1000, isSidechain=True),
        _usage_node("off-branch", "pruned-assistant", 2000),
    ]

    def append(*new_rows: dict[str, Any]) -> None:
        with path.open("a", encoding="utf-8") as handle:
            handle.writelines(json.dumps(row) + "\n" for row in new_rows)

    assert latest_context_tokens(path) == 0
    append(*rows)
    assert latest_context_tokens(path) == 60
    append({"type": "system", "subtype": "compact_boundary", "uuid": "compact",
            "logicalParentUuid": "old-assistant"})
    assert latest_context_tokens(path) == 0
    append(_usage_node("new-assistant", "compact", 10))
    assert latest_context_tokens(path) == 20
    assert latest_context_tokens(path, up_to_uuid="old-assistant") == 60
    assert latest_context_tokens(path, up_to_uuid="compact") == 0
    assert latest_context_tokens(path, up_to_uuid="side-assistant") == 0


def test_live_context_tracks_calls_not_turn_aggregate(tmp_path: Path) -> None:
    events: list[dict[str, Any]] = []
    rt = ClaudeExplainRuntime(ExplainRuntimeConfig(workspace_root=tmp_path, cache_dir=tmp_path), on_event=events.append)

    async def exercise() -> None:
        async def stream(kind: str, **payload: Any) -> None:
            await rt._handle_stdout_frame({"type": "stream_event", "event": {"type": kind, **payload}})

        await rt._handle_stdout_frame({"type": "assistant", "message": {
            "usage": {"input_tokens": 100}, "content": [{"type": "text", "text": "answer"}],
        }})
        await stream("message_start", message={"usage": {"input_tokens": 200, "cache_read_input_tokens": 50}})
        await stream("message_delta", usage={"input_tokens": 210, "cache_read_input_tokens": None, "output_tokens": 99})
        await stream("message_delta", usage={"output_tokens": 120})
        await stream("message_start", message={"usage": {"input_tokens": 20}})
        await stream("message_delta", usage={"cache_creation_input_tokens": 2})
        await rt._handle_stdout_frame({"type": "assistant", "message": {"usage": {"input_tokens": 23}}})
        await rt._handle_stdout_frame({"type": "result", "usage": {"input_tokens": 5000}})
        assert rt._turn.usage == {"input_tokens": 5000}
        assert rt.status_snapshot()["context_tokens"] == 23
        await rt._handle_stdout_frame({"type": "system", "subtype": "compact_boundary"})
        assert [e["status"]["context_tokens"] for e in events if e["type"] == "explain_runtime_status"] == [
            100, 250, 260, 20, 22, 23, 0,
        ]

    asyncio.run(exercise())


def test_cold_session_context_and_resume_at_anchor(tmp_path: Path) -> None:
    config, _, _ = _make_stub_env(tmp_path)
    transcripts = TranscriptsBundle.from_workspace_config(config)
    bundle = ExplainerBundle.from_workspace_config(config, transcript_port=transcripts.store)
    path = Path(session_jsonl_path(transcripts.store.locator.sessions_root, bundle._explain_cwd_real(), _SID_A))
    path.parent.mkdir(parents=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in (
        _usage_node("older", None, 10), _usage_node("latest", "older", 100),
    )), encoding="utf-8")
    persisted = bundle._runtime_state["main"] = {"active_session_id": _SID_A}

    async def exercise() -> None:
        async with _serve(config, (transcripts, bundle)) as (http, base):
            async def context_tokens() -> int:
                response = await http.fetch(base + "/api/explain/session")
                return json.loads(response.body)["runtime"]["context_tokens"]

            assert await context_tokens() == 110
            persisted["context_dirty"] = True
            assert await context_tokens() == 0
            runtime = bundle.runtime
            try:
                await runtime.ensure_started(session_id=_SID_A, resume=True, fork_session=True, resume_at_uuid="older")
                assert runtime.status_snapshot()["context_tokens"] == 20
                await runtime.ensure_started(force_restart=True)
                assert runtime.status_snapshot()["context_tokens"] == 0
            finally:
                await runtime.close()

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()
        transcripts.close()


def test_legacy_lean_verify_uses_verifier_budget_off_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, _, _ = _make_stub_env(tmp_path)
    bundle = ExplainerBundle.from_workspace_config(config)

    def verify(code: str, *, timeout_s: float) -> dict[str, Any]:
        assert threading.current_thread() is not threading.main_thread()
        assert timeout_s == 180.0
        return {"status": "verified", "verified": True, "code": code}

    async def reject_shared_http_worker(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("Legacy verification must not use the 125s HTTP worker deadline")

    monkeypatch.setattr(bundle._snippet, "verify", verify)
    monkeypatch.setattr("mpworkspace.handler_base.BaseHandler._run", reject_shared_http_worker)

    async def exercise() -> None:
        async with _serve(config, (bundle,)) as (http, base):
            code = "example : True := trivial"
            status, result = await _post(http, base + "/api/lean/verify", {"code": code, "timeout_s": 200})
            assert status == 200 and result == {"status": "verified", "verified": True, "code": code}
            status, _ = await _post(http, base + "/api/lean/verify", {"code": code, "timeout_s": -1})
            assert status == 400

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()


# ── S-04 ────────────────────────────────────────────────────────────────────


def test_s04_stream_handler_subagent_isolation_tool_result_and_system_frames(tmp_path: Path) -> None:
    """Subagent output updates activity without entering the main turn or its tool records."""
    events: list[dict[str, Any]] = []
    cfg = ExplainRuntimeConfig(workspace_root=tmp_path, cache_dir=tmp_path / "cache")
    rt = ClaudeExplainRuntime(cfg, on_event=events.append)

    async def drive() -> None:
        rt._turn_done_future = asyncio.get_running_loop().create_future()
        # Main user replay + main assistant tool_use
        await rt._handle_stdout_frame({"type": "user", "isReplay": True, "uuid": "main-u-1", "message": {"role": "user", "content": "hi"}})
        await rt._handle_stdout_frame({
            "type": "assistant", "uuid": "main-a-1",
            "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu-main", "name": "Read", "input": {"file_path": "a.py"}}]},
        })
        # Subagent user & assistant frames MUST NOT overwrite main UUIDs or inject tools/blocks.
        await rt._handle_stdout_frame({
            "type": "user", "parent_tool_use_id": "tu-sub", "isReplay": True, "uuid": "sub-u-9",
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu-sub-inner", "content": "leaked"}]},
        })
        await rt._handle_stdout_frame({
            "type": "assistant", "parent_tool_use_id": "tu-sub", "uuid": "sub-a-9",
            "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu-sub-inner", "name": "Grep", "input": {}}]},
        })
        assert rt._turn.user_uuid == "main-u-1"
        assert rt._turn.assistant_uuid == "main-a-1"
        assert "tool:tu-sub-inner" not in rt._activity_by_id
        assert not any(b.get("id") == "tu-sub-inner" or b.get("tool_use_id") == "tu-sub-inner" for b in rt._turn.blocks)

        # Main tool_result finishes tool:tu-main and appends tool_result block.
        await rt._handle_stdout_frame({
            "type": "user", "uuid": "main-tr-1",
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu-main", "is_error": False, "content": "file body"}]},
        })
        assert rt._activity_by_id["tool:tu-main"]["status"] == "done"
        assert any(b.get("type") == "tool_result" and b.get("tool_use_id") == "tu-main" and b.get("content") == "file body" for b in rt._turn.blocks)

        await rt._handle_stdout_frame({"type": "assistant", "message": {"content": [{
            "type": "tool_use", "id": "tu-sub", "name": "Agent",
            "input": {"description": "inspect sources", "subagent_type": "Explore"},
        }]}})
        await rt._handle_stdout_frame({"type": "system", "subtype": "task_started", "task_id": "t-sub-1",
                                       "tool_use_id": "tu-sub", "description": "research"})
        assert rt.status_snapshot()["phase"] == "subagent"
        assert rt._activity_by_id["task:t-sub-1"] is rt._activity_by_id["sub:tu-sub"]
        assert rt._activity_by_id["sub:tu-sub"]["output_tail"] == "leaked"
        await rt._handle_stdout_frame({"type": "system", "subtype": "task_progress", "task_id": "t-sub-1", "last_tool_name": "Glob"})
        status_count = len(events)
        for text in ("x" * 650, "tail"):
            await rt._handle_stdout_frame({"type": "stream_event", "parent_tool_use_id": "tu-sub", "event": {
                "type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text},
            }})
        assert len(events) == status_count
        [activity] = [a for a in rt.status_snapshot()["activities"] if a["kind"] == "subagent"]
        assert activity["task_id"] == "t-sub-1" and activity["tool_use_id"] == "tu-sub"
        assert activity["label"] == "Explore" and activity["elapsed_s"] >= 0
        assert activity["status"] == "running" and activity["last_tool"] == "Glob"
        assert activity["output_tail"] == "x" * 596 + "tail"
        assert not any(b.get("type") == "text" for b in rt._turn.blocks)
        await rt._handle_stdout_frame({"type": "system", "subtype": "task_notification", "task_id": "t-sub-1", "status": "completed", "summary": "done"})
        assert rt._activity_by_id["task:t-sub-1"]["status"] == "done"
        assert rt._subagent_status_timer is None
        assert events[-1]["status"]["activities"][-1]["output_tail"] == "done"
        await rt._handle_stdout_frame({"type": "system", "subtype": "status", "status": "compacting"})
        assert rt.status_snapshot()["phase"] == "compacting"
        await rt._handle_stdout_frame({"type": "system", "subtype": "compact_boundary", "compact_metadata": {"trigger": "manual"}})
        assert rt._turn.compact_before is True
        assert rt._activity_by_id["compact"]["status"] == "done"
        assert any(ev["type"] == "explain_compact" for ev in events)

    asyncio.run(drive())


# ── S-05 ────────────────────────────────────────────────────────────────────


def test_s05_from_workspace_config_wires_default_release_lease_factory(tmp_path: Path) -> None:
    """S-05: ExplainerBundle.from_workspace_config pins the CLI binary with an active flock lease by default."""
    config, _dump, _cli = _make_stub_env(tmp_path, pin_binary=True)
    transcripts = TranscriptsBundle.from_workspace_config(config)
    bundle = ExplainerBundle.from_workspace_config(config, transcript_port=transcripts.store)

    async def exercise() -> None:
        async with _serve(config, (transcripts, bundle)) as (http, base):
            code, res = await _post(http, base + "/api/explain/ask", {"question": "pin check"})
            assert code == 200 and res["ok"] is True
            st = bundle.runtime.status_snapshot()
            assert st["binary_pinned"] is True
            assert st["pin_error"] == ""
            assert st["pinned_version"] == "2.1.320"
            assert Path(st["pinned_binary"]).is_file()
        await bundle.runtime.close()

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()
        transcripts.close()


# ── S-06 ────────────────────────────────────────────────────────────────────


def test_s06_jobs_past_200_visible_across_job_watch_ws_and_attempt_switch(tmp_path: Path) -> None:
    """S-06: With 205 attempts in SQLite, attempt #205 appears in /api/explain/job, /api/explain/watch, /ws/explain, and /api/explain/turn/attempt."""
    real_tmp = tmp_path.resolve()
    config = _Config(docs_root=real_tmp / "docs", state_dir=real_tmp / "state", cache_dir=real_tmp / "cache",
                     tmux_socket=f"mp-s06-{real_tmp.name}")
    for d in ("docs", "state", "cache"):
        (real_tmp / d).mkdir()
    engine = ExplainerEngine(real_tmp / "state" / "explainer.sqlite3")
    for i in range(204):
        j = engine.start_job(f"hist-{i}")
        engine.complete_job(j.attempt_id, j.generation, f"ans-{i}")
    # Turn #205 has two attempts so /api/explain/turn/attempt can switch by version.
    j205_v1 = engine.start_job("turn-205")
    engine.complete_job(j205_v1.attempt_id, j205_v1.generation, "v1")
    j205_v2 = engine.start_retry_job("turn-205")

    bundle = ExplainerBundle(engine, state_file=real_tmp / "state" / "explainer-state.json")
    bundle._job_snapshot(j205_v2, eid="main", kind="ask", status="running")

    async def exercise() -> None:
        async with _serve(config, (bundle,)) as (http, base):
            # 1. GET /api/explain/job returns #205
            resp = await http.fetch(base + "/api/explain/job", headers=_FETCH)
            job_ids = [j["job_id"] for j in json.loads(resp.body)["jobs"]]
            assert j205_v2.attempt_id in job_ids

            # 2. POST /api/explain/turn/attempt switches by version past row 200
            code, sw = await _post(http, base + "/api/explain/turn/attempt", {"turn_id": "turn-205", "version": 2})
            assert code == 200 and sw["switched"] is True and sw["state"]["attempt_id"] == j205_v2.attempt_id

            # 3. /ws/explain initial snapshot includes #205
            ws_url = base.replace("http://", "ws://", 1) + "/ws/explain"
            origin = next(iter(config.allowed_origins))
            ws = await websocket_connect(HTTPRequest(ws_url, headers={"Origin": origin}))
            try:
                ws_job_ids: set[str] = set()
                for _ in range(210):
                    raw = await asyncio.wait_for(ws.read_message(), 2.0)
                    msg = json.loads(raw)
                    if msg.get("type") == "explain_job":
                        ws_job_ids.add(msg["job_id"])
                        if j205_v2.attempt_id in ws_job_ids:
                            break
                assert j205_v2.attempt_id in ws_job_ids
            finally:
                ws.close()

            # 4. /api/explain/watch initial snapshot includes #205
            parser = SseParser()
            q: asyncio.Queue = asyncio.Queue()

            def _on_chunk(chunk: bytes) -> None:
                for ev in parser.feed(chunk):
                    q.put_nowait(ev)

            fut = http.fetch(HTTPRequest(base + "/api/explain/watch", headers=_FETCH, streaming_callback=_on_chunk, request_timeout=5),
                             raise_error=False)
            seen_sse_jobs: set[str] = set()
            for _ in range(10):
                ev = await asyncio.wait_for(q.get(), 2.0)
                data = json.loads(ev.data)
                if data.get("type") == "explain_job":
                    seen_sse_jobs.add(data["job_id"])
                    if j205_v2.attempt_id in seen_sse_jobs:
                        break
            fut.cancel()
            assert j205_v2.attempt_id in seen_sse_jobs

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()
        engine.close()


# ── S-07 ────────────────────────────────────────────────────────────────────


def test_s07_watch_sse_emits_unnamed_data_frames_for_all_explain_events(tmp_path: Path) -> None:
    """S-07: /api/explain/watch emits unnamed SSE frames (event=None) with JSON type for all explain_* events."""
    real_tmp = tmp_path.resolve()
    config = _Config(docs_root=real_tmp / "docs", state_dir=real_tmp / "state", cache_dir=real_tmp / "cache",
                     tmux_socket=f"mp-s07-{real_tmp.name}")
    for d in ("docs", "state", "cache"):
        (real_tmp / d).mkdir()
    engine = ExplainerEngine(real_tmp / "state" / "explainer.sqlite3")
    rt_cfg = ExplainRuntimeConfig(workspace_root=real_tmp / "docs", cache_dir=real_tmp / "cache")
    bundle = ExplainerBundle(engine, runtime_config=rt_cfg, runtime=ClaudeExplainRuntime(rt_cfg))

    async def exercise() -> None:
        async with _serve(config, (bundle,)) as (http, base):
            parser = SseParser()
            q: asyncio.Queue = asyncio.Queue()

            def _on_chunk(c: bytes) -> None:
                for e in parser.feed(c):
                    q.put_nowait(e)

            fut = http.fetch(
                HTTPRequest(base + "/api/explain/watch", headers=_FETCH,
                            streaming_callback=_on_chunk,
                            request_timeout=5),
                raise_error=False,
            )
            # Drain initial watch_sync + unnamed explain_stream_refresh + unnamed explain_runtime_status.
            initial = [await asyncio.wait_for(q.get(), 2.0) for _ in range(3)]
            unnamed_types = {json.loads(e.data)["type"] for e in initial if e.event is None}
            assert "explain_stream_refresh" in unnamed_types
            assert "explain_runtime_status" in unnamed_types

            # Emit live explain_* events: all must arrive unnamed (event is None) for EventSource.onmessage.
            for kind in ("explain_job", "explain_live_delta", "explain_note_draft", "explain_remediation_draft", "explain_config"):
                bundle._emit_engine_event(kind, {"eid": "main", "probe": kind})
            received = [await asyncio.wait_for(q.get(), 2.0) for _ in range(5)]
            fut.cancel()
            assert all(ev.event is None for ev in received)
            assert [json.loads(ev.data)["type"] for ev in received] == [
                "explain_job", "explain_live_delta", "explain_note_draft", "explain_remediation_draft", "explain_config",
            ]

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()
        engine.close()


# ── S-08 ────────────────────────────────────────────────────────────────────


def test_s08_cancel_queued_job_does_not_interrupt_active_running_turn(tmp_path: Path) -> None:
    """S-08: Canceling queued job B while job A holds the runtime never calls runtime.interrupt() and lets job A finish."""
    config, dump, _cli = _make_stub_env(tmp_path, pin_binary=False)
    transcripts = TranscriptsBundle.from_workspace_config(config)
    bundle = ExplainerBundle.from_workspace_config(config, transcript_port=transcripts.store)

    async def exercise() -> None:
        async with _serve(config, (transcripts, bundle)) as (http, base):
            c1, job_a = await _post(http, base + "/api/explain/ask", {"question": "SLOW_TURN job A", "background": True})
            assert c1 == 200 and job_a["ok"] is True
            # Wait until job A actually owns the runtime.
            for _ in range(100):
                if bundle._active_attempt_by_eid.get("main") == job_a["job"]["job_id"] and bundle.runtime.is_busy():
                    break
                await asyncio.sleep(0.02)
            assert bundle._active_attempt_by_eid.get("main") == job_a["job"]["job_id"]

            # Queue job B behind job A, then immediately cancel job B.
            c2, job_b = await _post(http, base + "/api/explain/ask", {"question": "queued job B", "background": True})
            assert c2 == 200 and job_b["ok"] is True
            c3, cancel_b = await _post(http, base + "/api/explain/job/cancel", {"job_id": job_b["job"]["job_id"]})
            assert c3 == 200 and cancel_b["canceled"] is True

            # Wait for both jobs to reach terminal states.
            for _ in range(150):
                st_a = bundle.engine.get_job(job_a["job"]["job_id"]).status
                st_b = bundle.engine.get_job(job_b["job"]["job_id"]).status
                if st_a != "running" and st_b != "running":
                    break
                await asyncio.sleep(0.02)
            assert bundle.engine.get_job(job_a["job"]["job_id"]).status == "completed"
            assert bundle.engine.get_job(job_b["job"]["job_id"]).status == "canceled"
        await bundle.runtime.close()

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()
        transcripts.close()

    rows = [json.loads(line) for line in dump.read_text().splitlines() if line.strip()]
    assert not any(r["kind"] == "interrupt" for r in rows), "canceling queued job B must never interrupt job A"


# ── S-11 ────────────────────────────────────────────────────────────────────


def test_s11_preview_candidate_sid_and_context_refs_validated_on_ask_and_retry(tmp_path: Path) -> None:
    """S-11: Unmatched preview_candidate_sid is excluded; bad context_refs (explainer-cwd, traversal, sensitive, >12) return 400."""
    config, _dump, _cli = _make_stub_env(tmp_path, pin_binary=False)
    docs = config.docs_root
    (docs / "notes.tex").write_text("hello", encoding="utf-8")
    (docs / "subdir").mkdir()
    (docs / ".ssh").mkdir()

    # Create a real session (_SID_A) and an internal explainer-cwd session (_SID_EXPLAIN).
    proj_dir = tmp_path.resolve() / "claude" / "projects" / "-work-real"
    proj_dir.mkdir(parents=True)
    (proj_dir / f"{_SID_A}.jsonl").write_text(
        json.dumps({"type": "user", "uuid": "u1", "sessionId": _SID_A, "cwd": "/work/real",
                    "message": {"role": "user", "content": "hi"}}) + "\n",
        encoding="utf-8",
    )
    ex_cwd = config.cache_dir / "explain-cwd"
    ex_cwd.mkdir(parents=True, exist_ok=True)
    ex_proj = tmp_path.resolve() / "claude" / "projects" / encode_project_dir(os.path.realpath(ex_cwd))
    ex_proj.mkdir(parents=True)
    (ex_proj / f"{_SID_EXPLAIN}.jsonl").write_text(
        json.dumps({"type": "user", "uuid": "u2", "sessionId": _SID_EXPLAIN, "cwd": str(ex_cwd),
                    "message": {"role": "user", "content": "internal"}}) + "\n",
        encoding="utf-8",
    )

    transcripts = TranscriptsBundle.from_workspace_config(config)
    bundle = ExplainerBundle.from_workspace_config(config, transcript_port=transcripts.store)

    captured_allowed: list[frozenset[str]] = []
    captured_peers: list[frozenset[str]] = []
    real_run_turn = bundle.runtime.run_turn

    async def spy_run_turn(*args, **kwargs):
        captured_allowed.append(kwargs.get("allowed_transcript_sids", frozenset()))
        captured_peers.append(kwargs.get("allowed_peer_targets", frozenset()))
        return await real_run_turn(*args, **kwargs)

    bundle.runtime.run_turn = spy_run_turn  # type: ignore[method-assign]

    async def exercise() -> None:
        async with _serve(config, (transcripts, bundle)) as (http, base):
            # 1. Unmatched preview_candidate_sid must NEVER enter allowed_transcript_sids.
            code, res = await _post(http, base + "/api/explain/ask", {
                "question": "check preview",
                "preview_ref": {"kind": "workspace_file", "rel_path": "notes.tex"},
                "preview_candidate_sid": _SID_B,
            })
            assert code == 200 and res["ok"] is True
            assert _SID_B not in captured_allowed[-1]
            assert not bundle._sessions["main"][-1]["request_snapshot"]["preview"]["candidate_sid"]

            # 2. Explainer-cwd session in context_refs -> 400
            c, _ = await _post(http, base + "/api/explain/ask", {
                "question": "bad ctx",
                "context_refs": [{"kind": "session", "sid": _SID_EXPLAIN}],
            })
            assert c == 400

            # 3. Missing session or non-UUID session -> 400
            c, _ = await _post(http, base + "/api/explain/ask", {
                "question": "bad sid",
                "context_refs": [{"kind": "session", "sid": "not-a-uuid"}],
            })
            assert c == 400

            # 4. Path-traversal and sensitive dir ref -> 400
            c, _ = await _post(http, base + "/api/explain/ask", {
                "question": "bad dir",
                "context_refs": [{"kind": "dir", "rel_path": "../outside"}],
            })
            assert c == 400
            c, _ = await _post(http, base + "/api/explain/ask", {
                "question": "sensitive dir",
                "context_refs": [{"kind": "dir", "rel_path": ".ssh"}],
            })
            assert c == 400

            # 5. >12 context_refs -> 400
            c, _ = await _post(http, base + "/api/explain/ask", {
                "question": "too many",
                "context_refs": [{"kind": "dir", "rel_path": "subdir"} for _ in range(13)],
            })
            assert c == 400

            # 6. Valid dir + valid session ref succeeds, and retry re-validates if directory disappears -> 400.
            c, ok_res = await _post(http, base + "/api/explain/ask", {
                "question": "valid ctx",
                "context_refs": [
                    {"kind": "dir", "rel_path": "subdir"},
                    {"kind": "session", "sid": _SID_A},
                ],
            })
            assert c == 200 and ok_res["ok"] is True
            assert captured_allowed[-1] == captured_peers[-1] == {_SID_A}

            c, followup = await _post(http, base + "/api/explain/ask", {"question": "follow up"})
            assert c == 200 and followup["ok"] is True
            assert captured_allowed[-1] == {_SID_A} and not captured_peers[-1]
            c, retry = await _post(http, base + "/api/explain/turn/retry", {
                "turn_id": followup["turn_id"], "background": False,
            })
            assert c == 200 and retry["ok"] is True
            assert captured_allowed[-1] == {_SID_A} and not captured_peers[-1]
            c, _ = await _post(http, base + "/api/explain/event/context", {
                "turn_id": ok_res["turn_id"], "excluded": True,
            })
            assert c == 200
            c, excluded_followup = await _post(http, base + "/api/explain/ask", {"question": "follow up again"})
            assert c == 200 and excluded_followup["ok"] is True
            assert not captured_allowed[-1] and not captured_peers[-1]

            (docs / "subdir").rmdir()
            c, _ = await _post(http, base + "/api/explain/turn/retry", {
                "turn_id": ok_res["turn_id"], "background": False,
            })
            assert c == 400
        await bundle.runtime.close()

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()
        transcripts.close()


# ── S-12 ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("rel_path", [
    "authorized_keys",
    "known_hosts",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "cert.p12",
    "bundle.pfx",
    "data.sqlite",
    "data.sqlite3",
    "app.db",
    "aws_credentials.json",
    "virtual-key-prod.txt",
    "db_password.yaml",
    "id_ecdsa.priv",
    "id_dsa.bak",
])
def test_s12_sensitive_path_blocks_all_14_legacy_patterns(tmp_path: Path, rel_path: str) -> None:
    """S-12: _is_sensitive_path and evaluate_pre_tool_hook deny all 14 legacy sensitive patterns."""
    (tmp_path / rel_path).write_text("secret", encoding="utf-8")
    cfg = ExplainRuntimeConfig(workspace_root=tmp_path, cache_dir=tmp_path / "cache")
    assert _is_sensitive_path(rel_path) is True
    assert evaluate_pre_tool_hook("Read", {"file_path": rel_path}, config=cfg)["permissionDecision"] == "deny"


# ── S-17 ────────────────────────────────────────────────────────────────────


# ── S-38 ────────────────────────────────────────────────────────────────────


def test_s38_lean_snippet_status_catches_oserror_on_version_probe(tmp_path: Path) -> None:
    """S-38: LeanSnippetVerifier.status() returns version='' instead of crashing when --version raises OSError."""
    binary = tmp_path / "lean"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)

    def broken_runner(*_args, **_kwargs):
        raise OSError("ENOEXEC")

    verifier = LeanSnippetVerifier(tmp_path / "sandbox", executable=str(binary), runner=broken_runner)
    st = verifier.status()
    assert st["available"] is True
    assert st["version"] == ""


def test_lean_snippet_status_non_blocking_returns_immediately_and_warms_once(tmp_path: Path) -> None:
    """status(non_blocking=True) never waits on `lean --version` and coalesces one background probe."""
    import threading
    import time
    from mpcore.process import ProcessResult

    binary = tmp_path / "lean"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    started = threading.Event()
    release = threading.Event()
    calls = 0

    def slow_runner(argv, **_kwargs):
        nonlocal calls
        calls += 1
        started.set()
        assert release.wait(timeout=3.0)
        return ProcessResult(
            argv=tuple(argv), returncode=0, stdout=b"Lean (version 4.99.0)\n", stderr=b"",
            timed_out=False, duration_ms=1.0,
        )

    verifier = LeanSnippetVerifier(tmp_path / "sandbox", executable=str(binary), runner=slow_runner)
    # Two concurrent non-blocking calls return immediately and coalesce into one background probe.
    first = verifier.status(non_blocking=True)
    second = verifier.status(non_blocking=True)
    assert first["available"] is True and first["version"] == ""
    assert second["available"] is True and second["version"] == ""
    assert started.wait(timeout=2.0)
    release.set()
    # Wait for background warm to finish populating cache.
    deadline = time.monotonic() + 2.0
    warm = first
    while time.monotonic() < deadline:
        warm = verifier.status(non_blocking=True)
        if warm["version"] == "Lean (version 4.99.0)":
            break
        time.sleep(0.01)
    assert warm["version"] == "Lean (version 4.99.0)"
    assert calls == 1


# ── S-41 ────────────────────────────────────────────────────────────────────


def test_s41_all_non_wildcard_explainer_routes_accept_trailing_slash(tmp_path: Path) -> None:
    """S-41: Every non-wildcard explainer route accepts an optional trailing slash."""
    real_tmp = tmp_path.resolve()
    for d in ("docs", "state", "cache"):
        (real_tmp / d).mkdir()
    config = _Config(docs_root=real_tmp / "docs", state_dir=real_tmp / "state", cache_dir=real_tmp / "cache",
                     tmux_socket=f"mp-s41-{real_tmp.name}")
    engine = ExplainerEngine(real_tmp / "state" / "explainer.sqlite3")
    bundle = ExplainerBundle(engine)

    async def exercise() -> None:
        async with _serve(config, (bundle,)) as (http, base):
            for path in ("/api/explain/config/", "/api/explain/session/", "/api/explain/job/",
                         "/api/explain/jobs/", "/api/explain/context-picker/"):
                resp = await http.fetch(base + path, headers=_FETCH, raise_error=False)
                assert resp.code == 200, f"{path} returned {resp.code}"

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()
        engine.close()
