"""Wave 7b-1 tests for ClaudeExplainRuntime subprocess driver, /ws/explain, and /api/explain/*."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import stat
import sys
import time
from typing import Any

import pytest
from tornado.httpclient import AsyncHTTPClient, HTTPRequest
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
from tornado.websocket import websocket_connect

from mpcore.evidence import EvidenceStore
from mpexplainer.bundle import ExplainerBundle
from mpexplainer.engine import ExplainerEngine
from mpexplainer.handoff import ConceptHandoffCoordinator
from mpexplainer.runtime import (
    ClaudeExplainRuntime,
    ExplainRuntimeConfig,
    build_explain_cli_argv,
    evaluate_pre_tool_hook,
)
from mpknowledge.vault import KnowledgeVault
from mptranscripts.store import TranscriptStore
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig, hash_password

_ORIGIN = "https://workspace.example.invalid"
_FETCH = {"Sec-Fetch-Site": "same-origin"}
_JSON_HEADERS = {**_FETCH, "Content-Type": "application/json"}
_TIMEOUT = 5.0
_PASSWORD = "wave7-explainer-pass"


_FAKE_CLI_SCRIPT = r'''
import json
import os
import sys

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

mode = os.environ.get("FAKE_CLAUDE_MODE", "normal")
session_id = "fake-session-1"
for i, arg in enumerate(sys.argv):
    if arg in ("--session-id", "--resume") and i + 1 < len(sys.argv):
        session_id = sys.argv[i + 1]

env_dump_path = os.environ.get("FAKE_CLAUDE_ENV_DUMP", "")
if env_dump_path:
    with open(env_dump_path, "w", encoding="utf-8") as fh:
        json.dump({
            "cwd": os.getcwd(),
            "argv": sys.argv,
            "claudecode_present": "CLAUDECODE" in os.environ,
            "child_session_present": "CLAUDE_CODE_CHILD_SESSION" in os.environ,
            "entrypoint_present": "CLAUDE_CODE_ENTRYPOINT" in os.environ,
            "disable_auto_compact": os.environ.get("DISABLE_AUTO_COMPACT"),
        }, fh)

stderr_flood = int(os.environ.get("FAKE_CLAUDE_STDERR_BYTES", "0") or 0)
if stderr_flood:
    # Unterminated stderr flood larger than the asyncio StreamReader line limit.
    sys.stderr.write("E" * stderr_flood)
    sys.stderr.flush()

pending_hook_results = {}
current_model = "sonnet"
current_effort = "high"

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    frame = json.loads(line)
    ftype = frame.get("type")

    if ftype == "control_request":
        req_id = frame["request_id"]
        req = frame.get("request") or {}
        sub = req.get("subtype")
        if sub == "initialize":
            emit({
                "type": "control_response",
                "response": {"subtype": "success", "request_id": req_id, "response": {"ok": True}},
            })
            emit({
                "type": "system",
                "subtype": "init",
                "session_id": session_id,
                "claude_code_version": "2.1.334-fake",
                "model": current_model,
            })
        elif sub == "set_model":
            current_model = str(req.get("model") or current_model)
            emit({
                "type": "control_response",
                "response": {"subtype": "success", "request_id": req_id, "response": {"model": current_model}},
            })
        elif sub == "apply_flag_settings":
            settings = req.get("settings") or {}
            if "effortLevel" in settings:
                current_effort = str(settings["effortLevel"])
            emit({
                "type": "control_response",
                "response": {"subtype": "success", "request_id": req_id, "response": {"effortLevel": current_effort}},
            })
        elif sub == "stop_task":
            emit({
                "type": "control_response",
                "response": {"subtype": "success", "request_id": req_id, "response": {"stopped": req.get("task_id")}},
            })
        elif sub == "interrupt":
            emit({
                "type": "control_response",
                "response": {"subtype": "success", "request_id": req_id, "response": {"interrupted": True}},
            })
            emit({
                "type": "result",
                "subtype": "interrupted",
                "is_error": True,
                "result": "interrupted_by_user",
                "session_id": session_id,
            })
        continue

    if ftype == "control_response":
        resp = frame.get("response") or {}
        req_id = resp.get("request_id")
        if req_id:
            pending_hook_results[req_id] = resp.get("response") or {}
        continue

    if ftype == "user":
        content = (frame.get("message") or {}).get("content", "")
        if isinstance(content, str) and content.startswith("HOOK_CHECK:"):
            spec = json.loads(content[len("HOOK_CHECK:"):])
            hook_req_id = "hook_1"
            emit({
                "type": "control_request",
                "request_id": hook_req_id,
                "request": {
                    "subtype": "hook_callback",
                    "callback_id": "explain_guard",
                    "input": {"tool_name": spec["tool_name"], "tool_input": spec["tool_input"]},
                },
            })
            # Wait for the runtime's PreToolUse control_response
            for reply_raw in sys.stdin:
                reply = json.loads(reply_raw)
                if reply.get("type") == "control_response":
                    r = reply["response"]
                    if r.get("request_id") == hook_req_id:
                        decision = r["response"]["hookSpecificOutput"]
                        emit({
                            "type": "stream_event",
                            "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                        })
                        emit({
                            "type": "stream_event",
                            "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": json.dumps(decision)}},
                        })
                        emit({
                            "type": "stream_event",
                            "event": {"type": "content_block_stop", "index": 0},
                        })
                        emit({
                            "type": "result",
                            "subtype": "success",
                            "is_error": False,
                            "result": json.dumps(decision),
                            "session_id": session_id,
                            "usage": {"input_tokens": 12, "output_tokens": 8},
                        })
                        break
            continue

        if isinstance(content, str) and content == "HUGE_STDOUT":
            sys.stdout.write("x" * 300000 + "\n")
            sys.stdout.flush()
            continue

        if isinstance(content, str) and content == "HANG_UNTIL_INTERRUPT":
            emit({
                "type": "stream_event",
                "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            })
            emit({
                "type": "stream_event",
                "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "partial..."}},
            })
            # Stay reading stdin so an interrupt control_request terminates the turn cleanly
            continue

        prompt_log = os.environ.get("FAKE_CLAUDE_PROMPT_LOG", "")
        if prompt_log:
            # Record the exact native payload; reply with a short ack so answers never quote prompts.
            with open(prompt_log, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"session_id": session_id, "content": content}) + "\n")
            reply = "ack"
        else:
            reply = f"[{current_model}/{current_effort}] " + str(content)
        emit({
            "type": "stream_event",
            "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
        })
        emit({
            "type": "stream_event",
            "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "checking"}},
        })
        emit({
            "type": "stream_event",
            "event": {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        })
        emit({
            "type": "stream_event",
            "event": {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hello "}},
        })
        emit({
            "type": "stream_event",
            "event": {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": reply}},
        })
        emit({
            "type": "stream_event",
            "event": {"type": "content_block_stop", "index": 1},
        })
        emit({
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "Hello " + reply,
            "session_id": session_id,
            "usage": {"input_tokens": 20, "output_tokens": 15},
        })
'''


def _write_fake_cli(tmp_path: Path) -> Path:
    script = tmp_path / "fake_claude_cli.py"
    script.write_text(_FAKE_CLI_SCRIPT, encoding="utf-8")
    return script


def _make_python_subprocess_factory(fake_cli: Path):
    async def _spawn(argv: list[str], *, cwd: Path, env: dict[str, str]):
        return await asyncio.create_subprocess_exec(
            sys.executable,
            "-u",
            str(fake_cli),
            *argv[1:],
            cwd=str(cwd),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )

    return _spawn


def _make_config(tmp_path: Path, *, require_password: bool = False) -> WorkspaceConfig:
    docs = tmp_path / "docs"
    docs.mkdir(exist_ok=True)
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    cache = tmp_path / "cache"
    cache.mkdir(exist_ok=True)
    kwargs: dict[str, Any] = {}
    if require_password:
        salt, digest = hash_password(_PASSWORD)
        kwargs = {
            "require_password": True,
            "password_salt": salt,
            "password_hash": digest,
            "cookie_secret": "k" * 64,
        }
    return WorkspaceConfig(
        docs_root=docs,
        state_dir=state,
        cache_dir=cache,
        allowed_origins={_ORIGIN},
        tmux_socket=f"wave7-{tmp_path.name}",
        **kwargs,
    )


@asynccontextmanager
async def _serve_app(app):
    sockets = bind_sockets(0, address="127.0.0.1")
    server = HTTPServer(app)
    server.add_sockets(sockets)
    http = AsyncHTTPClient(force_instance=True)
    port = sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    ws_base = f"ws://127.0.0.1:{port}"
    opened_sockets: list[Any] = []
    try:
        yield http, base, ws_base, opened_sockets
    finally:
        for sock in opened_sockets:
            sock.close()
            if getattr(sock, "stream", None) is not None:
                sock.stream.close()
        await asyncio.sleep(0.02)
        server.stop()
        try:
            await asyncio.wait_for(server.close_all_connections(), _TIMEOUT)
        finally:
            http.close()
            close_workspace_app(app)


def test_build_explain_cli_argv_and_pre_tool_hook_policy(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    cache = tmp_path / "cache"
    cache.mkdir()
    safe_file = ws / "paper.tex"
    safe_file.write_text("section 1", encoding="utf-8")
    env_file = ws / ".env"
    env_file.write_text("SECRET=1", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("external", encoding="utf-8")
    (ws / "escape.txt").symlink_to(outside)

    cfg = ExplainRuntimeConfig(
        workspace_root=ws,
        cache_dir=cache,
        model_alias="opus",
        effort="xhigh",
        search_enabled=False,
        multi_agent_enabled=False,
        peer_inquiry_enabled=False,
        lean_auto="off",
    )

    argv = build_explain_cli_argv(
        cfg,
        eid="main",
        session_id="sid-123",
        resume=True,
        settings_file=cache / "flag-settings.json",
        system_prompt_file=cache / "system-prompt.md",
        mcp_config_file=cache / "mcp-config.json",
        resume_at_uuid="u-prev",
    )
    assert argv[:7] == [
        "claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
    ]
    assert "--include-partial-messages" in argv
    assert "--await-initialize" in argv
    assert argv[argv.index("--disallowedTools") + 1] == "Edit,Write,NotebookEdit,Bash,PowerShell"
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--setting-sources") + 1] == ""
    assert argv[argv.index("--strict-mcp-config") + 1] == "--mcp-config"
    assert argv[argv.index("--resume") + 1] == "sid-123"
    assert argv[argv.index("--resume-session-at") + 1] == "u-prev"
    assert "--resume-drops-turn" not in argv, "the CLI refuses it when later turns are left behind as well"

    # Mutating and shell tools always denied
    for tool in ("Edit", "Write", "NotebookEdit", "Bash", "PowerShell"):
        res = evaluate_pre_tool_hook(tool, {"command": "id"}, config=cfg)
        assert res["permissionDecision"] == "deny"

    # Feature-gated tools denied when disabled
    assert evaluate_pre_tool_hook("WebSearch", {"query": "test"}, config=cfg)["permissionDecision"] == "deny"
    assert evaluate_pre_tool_hook("WebFetch", {"url": "https://example.com"}, config=cfg)["permissionDecision"] == "deny"
    assert evaluate_pre_tool_hook("Agent", {"prompt": "hi"}, config=cfg)["permissionDecision"] == "deny"
    assert evaluate_pre_tool_hook("SendMessage", {"to": "peer"}, config=cfg)["permissionDecision"] == "deny"
    assert evaluate_pre_tool_hook("mcp__ExplainTools__lean_verify", {}, config=cfg)["permissionDecision"] == "deny"

    # Read containment and sensitive-file blocking
    assert evaluate_pre_tool_hook("Read", {"file_path": str(safe_file)}, config=cfg)["permissionDecision"] == "allow"
    assert evaluate_pre_tool_hook("Read", {"file_path": "paper.tex"}, config=cfg)["permissionDecision"] == "allow"
    assert evaluate_pre_tool_hook("Read", {"file_path": str(outside)}, config=cfg)["permissionDecision"] == "deny"
    assert evaluate_pre_tool_hook("Read", {"file_path": str(ws / "escape.txt")}, config=cfg)["permissionDecision"] == "deny"
    assert evaluate_pre_tool_hook("Read", {"file_path": "../outside.txt"}, config=cfg)["permissionDecision"] == "deny"
    for secret_name in (".env", "api_token.txt", "my_secret.json", "session_cookie.txt", "priv.key", "cert.pem", ".ssh/id_rsa", ".git/config"):
        assert evaluate_pre_tool_hook("Read", {"file_path": secret_name}, config=cfg)["permissionDecision"] == "deny", secret_name

    # Transcript read gated by allowed_transcript_sids
    assert evaluate_pre_tool_hook(
        "mcp__ExplainTools__read_source_transcript",
        {"session_id": "sid-other"},
        config=cfg,
        allowed_transcript_sids=frozenset({"sid-allowed"}),
    )["permissionDecision"] == "deny"
    assert evaluate_pre_tool_hook(
        "mcp__ExplainTools__read_source_transcript",
        {"session_id": "sid-allowed"},
        config=cfg,
        allowed_transcript_sids=frozenset({"sid-allowed"}),
    )["permissionDecision"] == "allow"

    # Enabling switches allows gated tools
    enabled_cfg = cfg.model_copy(update={"search_enabled": True, "multi_agent_enabled": True, "peer_inquiry_enabled": True})
    assert evaluate_pre_tool_hook("WebSearch", {"query": "x"}, config=enabled_cfg)["permissionDecision"] == "allow"
    assert evaluate_pre_tool_hook("Agent", {"prompt": "x"}, config=enabled_cfg)["permissionDecision"] == "allow"
    sid = "11111111-2222-4333-8444-555555555555"
    linked = frozenset({"peer", sid})
    assert evaluate_pre_tool_hook("SendMessage", {"to": "Peer"}, config=enabled_cfg,
                                  allowed_peer_targets=linked)["permissionDecision"] == "allow"
    # Legacy limits: only sessions linked to this turn; "Title [ref]" needs a matching sid prefix.
    assert evaluate_pre_tool_hook("SendMessage", {"to": "peer"}, config=enabled_cfg)["permissionDecision"] == "deny"
    assert evaluate_pre_tool_hook("SendMessage", {"to": "other"}, config=enabled_cfg,
                                  allowed_peer_targets=linked)["permissionDecision"] == "deny"
    assert evaluate_pre_tool_hook("SendMessage", {"to": "peer [11111111]"}, config=enabled_cfg,
                                  allowed_peer_targets=linked)["permissionDecision"] == "allow"
    assert evaluate_pre_tool_hook("SendMessage", {"to": "peer [99999999]"}, config=enabled_cfg,
                                  allowed_peer_targets=linked)["permissionDecision"] == "deny"
    assert evaluate_pre_tool_hook("SendMessage", {}, config=enabled_cfg,
                                  allowed_peer_targets=linked)["permissionDecision"] == "deny"


def test_claude_explain_runtime_live_subprocess_protocol_hooks_interrupt_recycle_and_reap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    cache = tmp_path / "cache"
    cache.mkdir()
    (ws / "notes.md").write_text("# Safe note\n", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("outside", encoding="utf-8")
    fake_cli = _write_fake_cli(tmp_path)
    env_dump = tmp_path / "child_env.json"

    # Inject parent Claude env vars to verify stripping from child environment.
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_CHILD_SESSION", "1")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")

    cfg = ExplainRuntimeConfig(
        workspace_root=ws,
        cache_dir=cache,
        model_alias="sonnet",
        effort="high",
        search_enabled=False,
        compaction_enabled=False,
    )

    deltas: list[dict[str, Any]] = []

    async def exercise() -> None:
        rt = ClaudeExplainRuntime(
            cfg,
            subprocess_factory=_make_python_subprocess_factory(fake_cli),
            env_overrides={"FAKE_CLAUDE_ENV_DUMP": str(env_dump)},
            mcp_servers={"ExplainTools": {"command": sys.executable, "args": ["-c", "pass"]}},
        )
        try:
            # 1. Start + initialize handshake + streaming deltas
            res = await rt.run_turn("Explain eigenvalues", on_delta=deltas.append)
            assert res["ok"] is True
            assert "Explain eigenvalues" in res["result"]
            assert any(d["type"] == "explain_live_delta" for d in deltas)
            pid = rt.status_snapshot()["pid"]
            assert isinstance(pid, int) and pid > 0

            # Verify 0600 private runtime files, 0700 isolated cwd, stripped parent env vars
            assert stat.S_IMODE((cache / "explain-cwd").stat().st_mode) == 0o700
            for fname in ("flag-settings.json", "system-prompt.md", "mcp-config.json"):
                fpath = cache / "explain-runtime" / fname
                assert fpath.is_file()
                assert stat.S_IMODE(fpath.stat().st_mode) == 0o600
            dumped = json.loads(env_dump.read_text(encoding="utf-8"))
            assert dumped["claudecode_present"] is False
            assert dumped["child_session_present"] is False
            assert dumped["entrypoint_present"] is False
            assert dumped["disable_auto_compact"] == "1"
            assert Path(dumped["cwd"]).resolve() == (cache / "explain-cwd").resolve()

            # 2. Live PreToolUse hook callback verification over bidirectional JSONL
            hook_cases = [
                ("Bash", {"command": "rm -rf /"}, "deny"),
                ("Read", {"file_path": str(outside)}, "deny"),
                ("WebSearch", {"query": "news"}, "deny"),
                ("Read", {"file_path": str(ws / "notes.md")}, "allow"),
            ]
            for tool_name, tool_input, expected in hook_cases:
                h_res = await rt.run_turn("HOOK_CHECK:" + json.dumps({"tool_name": tool_name, "tool_input": tool_input}))
                assert h_res["ok"] is True
                decision = json.loads(h_res["result"])
                assert decision["permissionDecision"] == expected, (tool_name, tool_input, decision)

            # 3. Live set_model, apply_flag_settings, stop_task
            m_res = await rt.set_model("opus")
            assert m_res["applied_live"] is True and m_res["model"] == "opus"
            f_res = await rt.apply_flag_settings({"effortLevel": "xhigh"})
            assert f_res["applied_live"] is True
            assert await rt.stop_task("task-42") is True
            res2 = await rt.run_turn("After switch")
            assert "[opus/xhigh] After switch" in res2["result"]

            # 4. Live interrupt cancels in-flight hanging turn cleanly
            turn_task = asyncio.create_task(rt.run_turn("HANG_UNTIL_INTERRUPT"))
            await asyncio.sleep(0.15)
            assert rt.is_busy() is True
            assert await rt.interrupt() is True
            interrupted = await asyncio.wait_for(turn_task, timeout=3.0)
            assert interrupted["is_error"] is True and interrupted["error"] == "interrupted_by_user"

            # 5. Recycle cleanly terminates and reaps child PID (zero zombie)
            rec = await rt.recycle(wait_seconds=2.0)
            assert rec["ok"] is True and rec["recycled"] is True
            assert rt.is_running() is False
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
        finally:
            await rt.close()

    asyncio.run(exercise())


def test_explainer_bundle_full_parity_routes_context_exclusion_notes_and_ws_explain(tmp_path: Path) -> None:
    real_tmp = tmp_path.resolve()
    config = _make_config(real_tmp, require_password=True)
    fake_cli = _write_fake_cli(real_tmp)

    # Create workspace doc + sensitive file for preview/resolve tests
    (config.docs_root / "paper.tex").write_text("\\section{Intro}\n", encoding="utf-8")
    (config.docs_root / ".env").write_text("TOKEN=hidden\n", encoding="utf-8")

    # Create verified transcript fixture for context-picker + attest/concept handoff
    t_file = real_tmp / "sess-live.jsonl"
    t_file.write_text(
        json.dumps({
            "sessionId": "sess-live",
            "uuid": "u-1",
            "type": "user",
            "message": {"role": "user", "content": "Explain spectral radius carefully."},
        }) + "\n",
        encoding="utf-8",
    )
    t_assets = real_tmp / "t-assets"
    t_assets.mkdir()
    transcripts = TranscriptStore(real_tmp / "state" / "transcripts.sqlite3", t_assets)
    transcripts.index_session("sess-live", t_file)

    vault_dir = real_tmp / "vault"
    vault_dir.mkdir()
    vault = KnowledgeVault(vault_dir, real_tmp / "state" / "kb.sqlite3")

    asset_dir = real_tmp / "explainer-assets"
    asset_dir.mkdir()
    (asset_dir / "diagram.svg").write_bytes(b"<svg></svg>")

    captured_prompts: list[str] = []
    sent_remediations: list[dict[str, Any]] = []
    attest_secret = "wave7-attest-hmac-secret"

    rt_cfg = ExplainRuntimeConfig(workspace_root=config.docs_root, cache_dir=config.cache_dir)
    rt = ClaudeExplainRuntime(rt_cfg, subprocess_factory=_make_python_subprocess_factory(fake_cli))

    async def _recording_runner(prompt: str, meta: dict[str, Any]) -> dict[str, Any]:
        captured_prompts.append(prompt)
        return await rt.run_turn(
            prompt,
            turn_id=meta["turn_id"],
            on_delta=meta["on_delta"],
            session_id=meta.get("session_id"),
            force_restart=bool(meta.get("force_restart")),
        )

    engine = ExplainerEngine(real_tmp / "state" / "explainer.sqlite3")
    bundle = ExplainerBundle(
        engine,
        handoff=ConceptHandoffCoordinator(EvidenceStore()),
        transcript_port=transcripts,
        lean_root=config.docs_root,
        runtime_config=rt_cfg,
        runtime=rt,
        turn_runner=_recording_runner,
        knowledge_vault=vault,
        asset_root=asset_dir,
        state_file=real_tmp / "state" / "explainer-state.json",
        attest_secret=attest_secret,
        remediate_sender=lambda payload: (sent_remediations.append(payload), {"ok": True, "status": "delivered"})[1],
    )

    async def exercise() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        async with _serve_app(app) as (http, base, ws_base, opened_sockets):
            # Log in to get session cookie
            login_resp = await http.fetch(
                base + "/login",
                method="POST",
                headers={**_FETCH, "Content-Type": "application/x-www-form-urlencoded"},
                body=f"password={_PASSWORD}&next=/",
                follow_redirects=False,
                raise_error=False,
            )
            assert login_resp.code == 302
            cookie = login_resp.headers["Set-Cookie"].split(";", 1)[0]
            auth_headers = {**_JSON_HEADERS, "Cookie": cookie}
            auth_get = {"Cookie": cookie}

            # 1. /ws/explain: bad Origin -> 4403, missing cookie -> 4401, valid -> watch_sync + live delta
            ws_bad_origin = await websocket_connect(HTTPRequest(
                ws_base + "/ws/explain",
                headers={"Origin": "https://evil.invalid", "Cookie": cookie},
            ))
            opened_sockets.append(ws_bad_origin)
            assert await asyncio.wait_for(ws_bad_origin.read_message(), _TIMEOUT) is None
            assert ws_bad_origin.close_code == 4403

            ws_unauth = await websocket_connect(HTTPRequest(
                ws_base + "/ws/explain",
                headers={"Origin": _ORIGIN},
            ))
            opened_sockets.append(ws_unauth)
            assert await asyncio.wait_for(ws_unauth.read_message(), _TIMEOUT) is None
            assert ws_unauth.close_code == 4401

            ws_ok = await websocket_connect(HTTPRequest(
                ws_base + "/ws/explain",
                headers={"Origin": _ORIGIN, "Cookie": cookie},
            ))
            opened_sockets.append(ws_ok)
            first_msg = json.loads(await asyncio.wait_for(ws_ok.read_message(), _TIMEOUT))
            assert first_msg["type"] == "explain_stream_refresh" and first_msg["reason"] == "watch_sync"
            # Runtime status frame arrives next
            rt_msg = json.loads(await asyncio.wait_for(ws_ok.read_message(), _TIMEOUT))
            assert rt_msg["type"] == "explain_runtime_status"

            # 2. /api/explain/config GET & POST
            cfg_get = await http.fetch(base + "/api/explain/config", headers=auth_get)
            assert json.loads(cfg_get.body)["model_alias"] == "opus"
            cfg_post = await http.fetch(
                base + "/api/explain/config",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"model_alias": "opus", "effort": "xhigh", "knowledge_mcp": True}),
            )
            assert cfg_post.code == 200
            assert json.loads(cfg_post.body)["model_alias"] == "opus"

            # 3. /api/explain/ask -> real context exclusion -> excluded turn omitted from native CLI payload!
            ask1 = await http.fetch(
                base + "/api/explain/ask",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"turn_id": "turn-secret-context", "question": "UNIQUE_MARKER_ALPHA explain"}),
            )
            assert ask1.code == 200
            ask1_body = json.loads(ask1.body)
            assert ask1_body["ok"] is True

            # Verify live delta arrived over /ws/explain
            ws_types: list[str] = []
            for _ in range(12):
                try:
                    raw = await asyncio.wait_for(ws_ok.read_message(), timeout=0.5)
                except TimeoutError:
                    break
                if raw:
                    ws_types.append(json.loads(raw).get("type", ""))
            assert "explain_live_delta" in ws_types

            # Exclude turn-secret-context via /api/explain/event/context
            excl = await http.fetch(
                base + "/api/explain/event/context",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"turn_id": "turn-secret-context", "excluded": True}),
            )
            assert excl.code == 200
            assert json.loads(excl.body)["excluded"] is True

            # Ask second turn: native CLI prompt MUST NOT include UNIQUE_MARKER_ALPHA!
            ask2 = await http.fetch(
                base + "/api/explain/ask",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"turn_id": "turn-follow-up", "question": "Second question"}),
            )
            assert ask2.code == 200
            assert len(captured_prompts) == 2
            assert "UNIQUE_MARKER_ALPHA" not in captured_prompts[1]

            # Re-include turn-secret-context: third prompt MUST include it!
            await http.fetch(
                base + "/api/explain/event/context",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"turn_id": "turn-secret-context", "excluded": False}),
            )
            ask3 = await http.fetch(
                base + "/api/explain/ask",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"turn_id": "turn-third", "question": "Third question"}),
            )
            assert ask3.code == 200
            assert "UNIQUE_MARKER_ALPHA" in captured_prompts[2]

            # 4. /api/explain/session & /api/explain/event/delete
            sess = json.loads((await http.fetch(base + "/api/explain/session?q=Second", headers=auth_get)).body)
            # Legacy unified stream: a user and an assistant event per turn.
            assert sess["total"] == 6 and sess["native_turns_count"] == 3
            assert any(hit["turn_id"] == "turn-follow-up" for hit in sess["hits"])
            assert sess["meta"]["eid"] == "main"

            # Legacy rule: succeeded turns cannot be deleted (400); only failed/canceled turns may be deleted.
            del_ok_turn = await http.fetch(
                base + "/api/explain/event/delete",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"event_id": "turn-third:assistant"}),
                raise_error=False,
            )
            assert del_ok_turn.code == 400
            sess_still = json.loads((await http.fetch(base + "/api/explain/session", headers=auth_get)).body)
            assert sess_still["total"] == 6

            # 5. Parity aliases: /api/explain/turn/retry, /api/explain/turn/attempt, /api/explain/job, /api/explain/job/cancel
            retry_resp = await http.fetch(
                base + "/api/explain/turn/retry",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"turn_id": "turn-follow-up", "background": False}),
            )
            assert retry_resp.code == 200
            retry_body = json.loads(retry_resp.body)
            assert retry_body["ok"] is True and retry_body["result"].startswith("Hello ")
            retry_job = retry_body["job"]
            assert retry_job["generation"] == 2 and retry_job["kind"] == "retry"
            # The retried attempt becomes the selected version; switching back to v1 is a CAS update.
            assert engine.get_turn_state("turn-follow-up").attempt_id == retry_job["attempt_id"]

            sw_resp = await http.fetch(
                base + "/api/explain/turn/attempt",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"turn_id": "turn-follow-up", "version": 1}),
            )
            assert sw_resp.code == 200 and json.loads(sw_resp.body)["switched"] is True

            job_get = await http.fetch(
                base + f"/api/explain/job?job_id={retry_job['attempt_id']}",
                headers=auth_get,
            )
            assert job_get.code == 200 and json.loads(job_get.body)["job"]["attempt_id"] == retry_job["attempt_id"]

            job_cancel = await http.fetch(
                base + "/api/explain/job/cancel",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"job_id": retry_job["attempt_id"]}),
            )
            # A finished job is reported, not canceled (legacy cancel semantics).
            assert job_cancel.code == 200 and json.loads(job_cancel.body)["canceled"] is False

            # 6. /api/explain/context-picker & /api/explain/preview/resolve
            picker = json.loads((await http.fetch(base + "/api/explain/context-picker", headers=auth_get)).body)
            assert any(item["sid"] == "sess-live" for item in picker["items"])

            prev_ok = await http.fetch(
                base + "/api/explain/preview/resolve",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"kind": "workspace_file", "rel_path": "paper.tex"}),
            )
            assert prev_ok.code == 200 and json.loads(prev_ok.body)["rel_path"] == "paper.tex"

            for bad_rel in ("../outside.tex", ".env"):
                prev_bad = await http.fetch(
                    base + "/api/explain/preview/resolve",
                    method="POST",
                    headers=auth_headers,
                    body=json.dumps({"kind": "workspace_file", "rel_path": bad_rel}),
                    raise_error=False,
                )
                assert prev_bad.code == 400

            # 7. /api/explain/runtime/stop-task & loopback-only /api/explain/runtime/recycle
            stop_resp = await http.fetch(
                base + "/api/explain/runtime/stop-task",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"task_id": "sub-1"}),
            )
            assert stop_resp.code == 200 and json.loads(stop_resp.body)["ok"] is True

            # Browser Sec-Fetch-Site header rejected on loopback-only recycle -> 403
            rec_browser = await http.fetch(
                base + "/api/explain/runtime/recycle",
                method="POST",
                headers=auth_headers,
                body=b"{}",
                raise_error=False,
            )
            assert rec_browser.code == 403
            rec_direct = await http.fetch(
                base + "/api/explain/runtime/recycle",
                method="POST",
                headers={"Cookie": cookie, "Content-Type": "application/json"},
                body=json.dumps({"wait_seconds": 1.0}),
            )
            assert rec_direct.code == 200 and json.loads(rec_direct.body)["recycled"] is True

            # 8. /api/explain/handoff/attest envelope (HMAC + replay); the full flow is covered in Wave 8 tests.
            attest_body = json.dumps({
                "hook_event_name": "PreToolUse",
                "prompt_id": "p-1",
                "session_id": "sess-live",
                "tool_name": "mcp__ConceptExplain__handoff_concept_question",
                "tool_use_id": "tu-1",
                "transcript_path": str(t_file),
            }, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ts_str = str(int(time.time()))
            sig = hmac.new(attest_secret.encode("utf-8"), ts_str.encode("utf-8") + b"\n" + attest_body, hashlib.sha256).hexdigest()

            bad_sig_resp = await http.fetch(
                base + "/api/explain/handoff/attest",
                method="POST",
                headers={"Cookie": cookie, "X-Concept-Hook-Ts": ts_str, "X-Concept-Hook-Sig": "0" * 64},
                body=attest_body,
                raise_error=False,
            )
            assert bad_sig_resp.code == 403

            att_off = await http.fetch(
                base + "/api/explain/handoff/attest",
                method="POST",
                headers={"Cookie": cookie, "X-Concept-Hook-Ts": ts_str, "X-Concept-Hook-Sig": sig},
                body=attest_body,
            )
            assert att_off.code == 200 and json.loads(att_off.body)["status"] == "disabled"

            # Replay of exact same HMAC envelope rejected -> 403
            att_replay = await http.fetch(
                base + "/api/explain/handoff/attest",
                method="POST",
                headers={"Cookie": cookie, "X-Concept-Hook-Ts": ts_str, "X-Concept-Hook-Sig": sig},
                body=attest_body,
                raise_error=False,
            )
            assert att_replay.code == 403 and json.loads(att_replay.body)["code"] == "hook_envelope_replayed"

            sub_off = await http.fetch(
                base + "/api/explain/handoff/concept",
                method="POST",
                headers={"Cookie": cookie, "Content-Type": "application/json"},
                body=json.dumps({"handoff_ticket": "x" * 32}),
            )
            assert json.loads(sub_off.body)["status"] == "disabled"

            # 9. Note preview, version, dismiss, and approve -> writes to KnowledgeVault!
            p1 = await http.fetch(
                base + "/api/explain/note/preview",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"event_id": "ev-note", "rel_path": "spectral.md", "content": "# V1"}),
            )
            assert p1.code == 200
            p2 = await http.fetch(
                base + "/api/explain/note/preview",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"event_id": "ev-note", "rel_path": "spectral.md", "content": "# V2"}),
            )
            assert len(json.loads(p2.body)["draft"]["versions"]) == 2

            ver_sw = await http.fetch(
                base + "/api/explain/note/version",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"event_id": "ev-note", "version": 1}),
            )
            assert ver_sw.code == 200 and json.loads(ver_sw.body)["draft"]["active_version"] == 1

            dis = await http.fetch(
                base + "/api/explain/note/dismiss",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"event_id": "ev-note"}),
            )
            assert dis.code == 200 and json.loads(dis.body)["draft"]["dismissed"] is True

            app_resp = await http.fetch(
                base + "/api/explain/note/approve",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"event_id": "ev-note", "rel_path": "spectral.md", "content": "# Spectral Radius\nMax |lambda|."}),
            )
            assert app_resp.code == 200
            assert vault.get_note("spectral.md") is not None

            # 10. Remediate & remediate/fold (version rejected with 400 version_unsupported)
            bundle._stage_remediation_draft("rem-1", command="fix lemma 2", target_sid="sess-live")
            fold_ver = await http.fetch(
                base + "/api/explain/remediate/fold",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"event_id": "rem-1", "action": "version"}),
                raise_error=False,
            )
            assert fold_ver.code == 400 and json.loads(fold_ver.body)["error"] == "version_unsupported"

            fold_skip = await http.fetch(
                base + "/api/explain/remediate/fold",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"event_id": "rem-1", "action": "skip"}),
            )
            assert fold_skip.code == 200 and json.loads(fold_skip.body)["proposal"]["skipped"] is True
            await http.fetch(
                base + "/api/explain/remediate/fold",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"event_id": "rem-1", "action": "save", "command": "fix lemma 2 rigorously"}),
            )

            rem_bad = await http.fetch(
                base + "/api/explain/remediate",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"event_id": "rem-1", "action": "skip"}),
                raise_error=False,
            )
            assert rem_bad.code == 400 and not sent_remediations

            # A skipped draft is never sent until restored (legacy semantics).
            rem_skipped = await http.fetch(
                base + "/api/explain/remediate",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"event_id": "rem-1", "action": "send"}),
                raise_error=False,
            )
            assert rem_skipped.code == 400 and not sent_remediations
            await http.fetch(
                base + "/api/explain/remediate/fold",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"event_id": "rem-1", "action": "unskip"}),
            )
            rem_redirect = await http.fetch(
                base + "/api/explain/remediate",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"event_id": "rem-1", "action": "send", "target_sid": "other-session"}),
                raise_error=False,
            )
            assert rem_redirect.code == 400 and not sent_remediations

            rem_send = await http.fetch(
                base + "/api/explain/remediate",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"event_id": "rem-1", "action": "send"}),
            )
            sent_body = json.loads(rem_send.body)
            assert rem_send.code == 200 and sent_body["ok"] is True and sent_body["status"] == "sent"
            assert len(sent_remediations) == 1
            assert sent_remediations[0]["command"] == "fix lemma 2 rigorously"
            assert sent_remediations[0]["target_sid"] == "sess-live"
            assert "fix lemma 2 rigorously" in sent_remediations[0]["notice"]
            rem_again = await http.fetch(
                base + "/api/explain/remediate",
                method="POST",
                headers=auth_headers,
                body=json.dumps({"event_id": "rem-1", "action": "send"}),
                raise_error=False,
            )
            assert rem_again.code == 400 and len(sent_remediations) == 1

            # 11. /api/explain/asset/(.+) with sandbox CSP and traversal rejection
            asset_ok = await http.fetch(base + "/api/explain/asset/diagram.svg", headers=auth_get)
            assert asset_ok.code == 200 and asset_ok.body == b"<svg></svg>"
            assert asset_ok.headers["Content-Security-Policy"] == "sandbox; default-src 'none'"
            asset_bad = await http.fetch(base + "/api/explain/asset/../outside.txt", headers=auth_get, raise_error=False)
            assert asset_bad.code in (400, 404)
        await rt.close()

    try:
        asyncio.run(exercise())
    finally:
        transcripts.close()
        vault.close()


def test_pre_tool_hook_strict_fail_closed_case_insensitive_and_grep_glob_symlink_hardening(tmp_path: Path) -> None:
    from mpexplainer.runtime import PRE_TOOL_HOOK_MATCHER

    ws = tmp_path / "workspace"
    ws.mkdir()
    cache = tmp_path / "cache"
    cache.mkdir()
    (ws / "paper.tex").write_text("ok", encoding="utf-8")
    src = ws / "src"
    src.mkdir()
    (src / "main.py").write_text("print(1)", encoding="utf-8")
    envdir = ws / "envdir"
    envdir.mkdir()
    (envdir / ".env").write_text("SECRET=1", encoding="utf-8")
    (envdir / "notes.md").write_text("notes", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data.txt").write_text("external", encoding="utf-8")
    linkdir = ws / "linkdir"
    linkdir.mkdir()
    (linkdir / "ok.md").write_text("ok", encoding="utf-8")
    (linkdir / "escape").symlink_to(outside, target_is_directory=True)
    aliasdir = ws / "aliasdir"
    aliasdir.mkdir()
    (aliasdir / "innocent.txt").symlink_to(envdir / ".env")
    brokendir = ws / "brokendir"
    brokendir.mkdir()
    (brokendir / "deploy.key").symlink_to(ws / "missing-target")

    cfg = ExplainRuntimeConfig(workspace_root=ws, cache_dir=cache, search_enabled=True, lean_auto="auto")

    def decide(tool: str, payload: dict[str, Any], config: ExplainRuntimeConfig = cfg) -> dict[str, Any]:
        return evaluate_pre_tool_hook(tool, payload, config=config)

    assert PRE_TOOL_HOOK_MATCHER == ".*"

    # Mutating tools denied in every casing; unknown tools and MCP aliases never default-allow.
    for tool in ("Bash", "BASH", "bash", "Write", "WRITE", "write", "Edit", "MultiEdit", "multiedit",
                 "NotebookEdit", "notebookedit", "Task", "TASK", "PowerShell", "powershell"):
        assert decide(tool, {"command": "id", "file_path": "paper.tex"})["permissionDecision"] == "deny", tool
    for tool in ("TodoWrite", "ExitPlanMode", "NotebookRead", "mcp__Other__read", "mcp__other__kb_get_note",
                 "mcp__ExplainTools__unknown", "mcp__ConceptKnowledge__kb_ingest_discussion", "SomethingNew"):
        res = decide(tool, {"file_path": "paper.tex"})
        assert res["permissionDecision"] == "deny", tool
    assert decide("SomethingNew", {})["permissionDecisionReason"] == "unknown or disallowed tool: SomethingNew"

    # Allowlist is matched case-insensitively.
    for tool in ("Read", "READ", "read"):
        assert decide(tool, {"file_path": "paper.tex"})["permissionDecision"] == "allow", tool
    assert decide("websearch", {"query": "x"})["permissionDecision"] == "allow"
    assert decide("MCP__EXPLAINTOOLS__KB_SEARCH", {})["permissionDecision"] == "allow"
    compute_cfg = cfg.model_copy(update={"external_mcp_allowlist": {"compute": ("*",)}})
    assert decide("MCP__COMPUTE__LEAN_VERIFY", {}, compute_cfg)["permissionDecision"] == "allow"
    assert decide("MCP__COMPUTE__LEAN_GOAL", {}, compute_cfg.model_copy(update={"lean_auto": "off"}))["permissionDecision"] == "deny"

    # Knowledge MCP read tools follow the knowledge_mcp switch.
    kb_tool = "mcp__ConceptKnowledge__kb_get_note"
    assert decide(kb_tool, {"note_id": "a.md"})["permissionDecision"] == "deny"
    kb_cfg = cfg.model_copy(update={"knowledge_mcp": True})
    assert decide(kb_tool, {"note_id": "a.md"}, kb_cfg)["permissionDecision"] == "allow"
    assert decide("mcp__ConceptKnowledge__kb_ingest_discussion", {}, kb_cfg)["permissionDecision"] == "deny"

    # Explicit in-root path is mandatory for Read/Grep/Glob.
    for tool in ("Read", "Grep", "Glob"):
        for payload in ({}, {"path": ""}, {"file_path": "", "path": "  "}, {"path": 5}):
            assert decide(tool, {"pattern": "x", **payload})["permissionDecision"] == "deny", (tool, payload)

    # Grep glob filters never bypass directory inspection.
    for glob in ("*", "*.*", "**/*", "**"):
        assert decide("Grep", {"pattern": "SECRET", "path": str(envdir), "glob": glob})["permissionDecision"] == "deny", glob
    assert decide("Grep", {"pattern": "x", "path": str(envdir), "glob": "*.md"})["permissionDecision"] == "allow"
    assert decide("Grep", {"pattern": "x", "path": str(src)})["permissionDecision"] == "allow"
    assert decide("Glob", {"pattern": "**/*", "path": str(envdir)})["permissionDecision"] == "deny"
    for glob in ("*.env", "*secret*", "*token*", "*.key", "*.pem", "{a,b}.py", "*.{py,env}", "src/{x}"):
        assert decide("Grep", {"pattern": "x", "path": str(src), "glob": glob})["permissionDecision"] == "deny", glob
        assert decide("Glob", {"pattern": glob, "path": str(src)})["permissionDecision"] == "deny", glob

    # Symlinks inside scanned directories: escape, alias to sensitive file, broken sensitive name -> deny.
    for directory in (linkdir, aliasdir, brokendir):
        for tool in ("Grep", "Glob"):
            payload = {"pattern": "*" if tool == "Glob" else "x", "path": str(directory)}
            assert decide(tool, payload)["permissionDecision"] == "deny", (tool, directory.name)
    assert decide("Grep", {"pattern": "x", "path": "aliasdir", "glob": "*.txt"})["permissionDecision"] == "deny"


_SCRUBBED_ENV_NAMES = (
    "OVERLEAF_SESSION", "CANVAS_BASE_URL", "AWS_ACCESS_KEY_ID", "OPENAI_ORG", "GEMINI_PROJECT",
    "SERVICE_TOKEN", "DB_PASSWORD", "SESSION_COOKIE", "APP_SECRET", "SIGNING_KEY",
    "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDECODE",
)


def test_child_env_scrubs_secret_shaped_variables_but_keeps_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _SCRUBBED_ENV_NAMES:
        monkeypatch.setenv(name, "placeholder-value")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("WAVE7_HARMLESS", "keep")
    cfg = ExplainRuntimeConfig(workspace_root=tmp_path, cache_dir=tmp_path)
    rt = ClaudeExplainRuntime(cfg, env_overrides={"EXPLICIT_OVERRIDE_TOKEN": "allowed"})
    env = rt._build_child_env()
    for name in _SCRUBBED_ENV_NAMES:
        assert name not in env, name
    assert env["WAVE7_HARMLESS"] == "keep"
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:9"
    assert env["EXPLICIT_OVERRIDE_TOKEN"] == "allowed"
    assert env["DISABLE_AUTOUPDATER"] == "1"


def _pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_runtime_timeout_kill_stream_overruns_serialized_recycle_and_bundle_close_sync(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    cache = tmp_path / "cache"
    cache.mkdir()
    fake_cli = _write_fake_cli(tmp_path)
    cfg = ExplainRuntimeConfig(workspace_root=ws, cache_dir=cache)

    async def exercise() -> None:
        # 1. Unterminated >64KiB stderr flood never deadlocks the child (bounded chunk reads).
        flood_rt = ClaudeExplainRuntime(
            cfg,
            subprocess_factory=_make_python_subprocess_factory(fake_cli),
            env_overrides={"FAKE_CLAUDE_STDERR_BYTES": str(1024 * 1024)},
        )
        try:
            res = await asyncio.wait_for(flood_rt.run_turn("after flood", timeout=10.0), 15.0)
            assert res["ok"] is True and "after flood" in res["result"]
        finally:
            await flood_rt.close()

        rt = ClaudeExplainRuntime(cfg, subprocess_factory=_make_python_subprocess_factory(fake_cli))
        try:
            # 2. Oversized stdout frame fails the turn cleanly and kills the child; next turn respawns.
            ok = await rt.run_turn("warmup")
            assert ok["ok"] is True
            pid1 = rt.status_snapshot()["pid"]
            huge = await asyncio.wait_for(rt.run_turn("HUGE_STDOUT", timeout=10.0), 15.0)
            assert huge["ok"] is False
            assert rt.is_running() is False
            assert _pid_gone(pid1)
            again = await rt.run_turn("recovered")
            assert again["ok"] is True and "recovered" in again["result"]

            # 3. run_turn timeout kills the child so stale frames never leak into the next turn.
            pid2 = rt.status_snapshot()["pid"]
            gen_before = rt.status_snapshot()["generation"]
            with pytest.raises(TimeoutError):
                await rt.run_turn("HANG_UNTIL_INTERRUPT", timeout=0.3)
            assert rt.is_running() is False and _pid_gone(pid2)
            fresh = await rt.run_turn("clean next turn")
            assert fresh["ok"] is True and "partial..." not in fresh["result"]
            assert all("partial..." not in str(b.get("text", "")) for b in fresh["blocks"])
            assert rt.status_snapshot()["generation"] == gen_before + 1

            # 4. Cancelling a turn also resets the child.
            pid3 = rt.status_snapshot()["pid"]
            hang = asyncio.create_task(rt.run_turn("HANG_UNTIL_INTERRUPT", timeout=30.0))
            await asyncio.sleep(0.2)
            hang.cancel()
            with pytest.raises(asyncio.CancelledError):
                await hang
            assert rt.is_running() is False and _pid_gone(pid3)

            # 5. recycle() serializes with the active turn via _turn_lock (waits, interrupts, then stops).
            await rt.run_turn("restart before recycle")
            hang2 = asyncio.create_task(rt.run_turn("HANG_UNTIL_INTERRUPT", timeout=30.0))
            await asyncio.sleep(0.2)
            assert rt._turn_lock.locked()
            rec = await asyncio.wait_for(rt.recycle(wait_seconds=0.2), 10.0)
            interrupted = await asyncio.wait_for(hang2, 5.0)
            assert interrupted["is_error"] is True and interrupted["error"] == "interrupted_by_user"
            assert rec["waited_for_turn"] is True and rec["recycled"] is True
            assert rt.is_running() is False and rt._turn_lock.locked() is False

            # 6. ExplainerBundle.close() synchronously terminates and reaps the live child.
            await rt.run_turn("bundle owned turn")
            live_pid = rt.status_snapshot()["pid"]
            assert isinstance(live_pid, int) and not _pid_gone(live_pid)
            bundle = ExplainerBundle(
                ExplainerEngine(tmp_path / "close.sqlite3"), runtime=rt, runtime_config=cfg,
            )
            bundle.close()
            assert rt.is_running() is False
            # The child already exited synchronously; asyncio's watcher reaps it on the next loop turns.
            for _ in range(200):
                if _pid_gone(live_pid):
                    break
                await asyncio.sleep(0.01)
            assert _pid_gone(live_pid)
        finally:
            await rt.close()

    asyncio.run(exercise())


def test_bundle_rotates_live_cli_session_on_exclusion_and_omits_excluded_turn_natively(tmp_path: Path) -> None:
    real_tmp = tmp_path.resolve()
    config = _make_config(real_tmp)
    fake_cli = _write_fake_cli(real_tmp)
    prompt_log = real_tmp / "native-prompts.jsonl"
    spawned: list[list[str]] = []
    base_factory = _make_python_subprocess_factory(fake_cli)

    async def recording_factory(argv: list[str], *, cwd: Path, env: dict[str, str]):
        spawned.append(list(argv))
        return await base_factory(argv, cwd=cwd, env=env)

    def _sid(argv: list[str]) -> str:
        return argv[argv.index("--session-id") + 1]

    def _native_payloads() -> list[dict[str, Any]]:
        return [json.loads(line) for line in prompt_log.read_text(encoding="utf-8").splitlines() if line]

    rt_cfg = ExplainRuntimeConfig(workspace_root=config.docs_root, cache_dir=config.cache_dir)
    rt = ClaudeExplainRuntime(
        rt_cfg, subprocess_factory=recording_factory, env_overrides={"FAKE_CLAUDE_PROMPT_LOG": str(prompt_log)},
    )
    bundle = ExplainerBundle(
        ExplainerEngine(real_tmp / "state" / "explainer.sqlite3"),
        runtime_config=rt_cfg,
        runtime=rt,
        state_file=real_tmp / "state" / "explainer-state.json",
    )

    async def exercise() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        async with _serve_app(app) as (http, base, _ws_base, _opened):
            async def ask(turn_id: str, question: str) -> dict[str, Any]:
                resp = await http.fetch(
                    base + "/api/explain/ask", method="POST", headers=_JSON_HEADERS,
                    body=json.dumps({"turn_id": turn_id, "question": question}),
                )
                return json.loads(resp.body)

            async def set_excluded(turn_id: str, excluded: bool) -> None:
                resp = await http.fetch(
                    base + "/api/explain/event/context", method="POST", headers=_JSON_HEADERS,
                    body=json.dumps({"turn_id": turn_id, "excluded": excluded}),
                )
                assert json.loads(resp.body)["excluded"] is excluded

            first = await ask("turn-a", "UNIQUE_MARKER_BETA explain")
            assert first["ok"] is True and len(spawned) == 1
            assert "UNIQUE_MARKER_BETA" in _native_payloads()[0]["content"]
            pid_a = rt.status_snapshot()["pid"]

            # Same context revision: the persistent CLI session is reused (no respawn).
            second = await ask("turn-b", "follow up")
            assert second["ok"] is True and len(spawned) == 1
            assert _native_payloads()[1]["session_id"] == _sid(spawned[0])

            await set_excluded("turn-a", True)

            # Exclusion forces force_restart with a fresh session_id, so the live CLI history that
            # contained turn-a is discarded and the rebuilt prompt is the sole context.
            third = await ask("turn-c", "after exclusion")
            assert third["ok"] is True
            assert len(spawned) == 2
            assert _sid(spawned[1]) != _sid(spawned[0])
            assert "--resume" not in spawned[1]
            assert rt.session_id == _sid(spawned[1])
            assert _pid_gone(pid_a)
            payloads = _native_payloads()
            fresh_session_payloads = [entry for entry in payloads if entry["session_id"] == _sid(spawned[1])]
            assert len(fresh_session_payloads) == 1
            assert "UNIQUE_MARKER_BETA" not in fresh_session_payloads[0]["content"]
            assert "[Prior turn turn-b]" in fresh_session_payloads[0]["content"]
            assert "after exclusion" in fresh_session_payloads[0]["content"]

            # Re-including rotates again and restores the turn into the rebuilt prompt.
            await set_excluded("turn-a", False)
            fourth = await ask("turn-d", "re-included")
            assert fourth["ok"] is True and len(spawned) == 3
            assert _sid(spawned[2]) not in {_sid(spawned[0]), _sid(spawned[1])}
            assert "UNIQUE_MARKER_BETA" in _native_payloads()[-1]["content"]

            # Succeeded turn-a cannot be deleted (400), whereas a failed turn can be deleted and rotates the session.
            refuse_del = await http.fetch(
                base + "/api/explain/event/delete", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"turn_id": "turn-a"}), raise_error=False,
            )
            assert refuse_del.code == 400
            failed_job = bundle.engine.start_job("turn-failed-del")
            bundle.engine.cancel_job(failed_job.attempt_id, failed_job.generation)
            bundle._sessions.setdefault("main", []).append({
                "event_id": "turn-failed-del", "turn_id": "turn-failed-del", "attempt_id": failed_job.attempt_id,
                "question": "failed q", "answer": "", "status": "failed",
            })
            ok_del = await http.fetch(
                base + "/api/explain/event/delete", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"event_id": "turn-failed-del:user"}),
            )
            assert ok_del.code == 200
            fifth = await ask("turn-e", "after delete")
            assert fifth["ok"] is True and len(spawned) == 4
            assert _sid(spawned[3]) not in {_sid(argv) for argv in spawned[:3]}
        await rt.close()

    asyncio.run(exercise())


def test_bundle_loopback_hardening_tickets_ws_pump_assets_config_ask_failure_and_note_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    import mpexplainer.bundle as bundle_module
    from mpexplainer.handoff import HandoffTicket, HandoffWitness
    from mpworkspace.app import BaseHandler
    from mpworkspace.bundles import BundleContext

    real_tmp = tmp_path.resolve()
    config = _make_config(real_tmp)
    fake_cli = _write_fake_cli(real_tmp)
    asset_dir = real_tmp / "explainer-assets"
    asset_dir.mkdir()
    (asset_dir / ".env").write_text("TOKEN=hidden", encoding="utf-8")
    (asset_dir / "api_secret.txt").write_text("hidden", encoding="utf-8")
    (asset_dir / "page.html").write_text("<script>alert(1)</script>", encoding="utf-8")
    (asset_dir / "app.js").write_text("alert(1)", encoding="utf-8")
    (asset_dir / "fig.png").write_bytes(b"\x89PNG")

    rt_cfg = ExplainRuntimeConfig(workspace_root=config.docs_root, cache_dir=config.cache_dir)
    rt = ClaudeExplainRuntime(rt_cfg, subprocess_factory=_make_python_subprocess_factory(fake_cli))
    runner_results: list[dict[str, Any]] = []

    async def failing_runner(prompt: str, meta: dict[str, Any]) -> dict[str, Any]:
        return runner_results.pop(0) if runner_results else {"ok": False, "error": "boom", "result": "partial"}

    engine = ExplainerEngine(real_tmp / "state" / "explainer.sqlite3")
    bundle = ExplainerBundle(
        engine,
        runtime_config=rt_cfg,
        runtime=rt,
        turn_runner=failing_runner,
        asset_root=asset_dir,
        state_file=real_tmp / "state" / "explainer-state.json",
    )

    # Route table uses the clean literal /ws/explain/? (optional trailing slash parity).
    patterns = [r[0] for r in bundle.routes(BundleContext(config=config, base_handler=BaseHandler))]
    assert "/ws/explain/?" in patterns and "/(?:ws/explain)" not in patterns

    # Bounded attest tickets: expired pruned, cap enforced oldest-first.
    clock = [1000.0]
    monkeypatch.setattr(bundle_module.time, "monotonic", lambda: clock[0])
    witness = HandoffWitness("s", "t", "h")
    for i in range(300):
        bundle._store_attest_ticket(HandoffTicket(f"t-{i}", witness))
    assert len(bundle._attest_tickets) == 256
    assert "t-0" not in bundle._attest_tickets and "t-299" in bundle._attest_tickets
    clock[0] += 61.0
    assert bundle._pop_attest_ticket("t-299") is None
    assert bundle._attest_tickets == {}
    monkeypatch.undo()

    loop_thread: list[int] = []
    write_threads: list[int] = []
    payload_threads: list[int] = []
    orig_write = bundle._write_state_bytes
    orig_payload = bundle._state_payload_bytes

    def spy_write(data: bytes) -> None:
        assert isinstance(data, bytes)
        write_threads.append(threading.get_ident())
        orig_write(data)

    def spy_payload() -> bytes:
        payload_threads.append(threading.get_ident())
        return orig_payload()

    bundle._write_state_bytes = spy_write  # type: ignore[method-assign]
    bundle._state_payload_bytes = spy_payload  # type: ignore[method-assign]

    async def exercise() -> None:
        loop_thread.append(threading.get_ident())
        app = create_workspace_app(config, bundles=(bundle,))
        async with _serve_app(app) as (http, base, ws_base, opened_sockets):
            port = base.rsplit(":", 1)[1]
            recycle = base + "/api/explain/runtime/recycle"

            # Loopback control routes: forbidden headers (even empty), non-loopback Host, body cap.
            for extra in (
                {"Host": "evil.example"},
                {"Host": f"evil.example:{port}"},
                {"Forwarded": "for=192.0.2.1"},
                {"X-Forwarded-Host": "evil.example"},
                {"Referer": ""},
                {"Sec-Fetch-Mode": "cors"},
                {"Sec-Fetch-Dest": "empty"},
                {"Sec-Fetch-User": "?1"},
            ):
                resp = await http.fetch(
                    recycle, method="POST", headers={"Content-Type": "application/json", **extra},
                    body=b"{}", raise_error=False,
                )
                assert resp.code == 403, extra
            big = await http.fetch(
                recycle, method="POST", headers={"Content-Type": "application/json"},
                body=b"{" + b" " * (70 * 1024) + b"}", raise_error=False,
            )
            assert big.code == 413
            for host in (f"localhost:{port}", f"127.0.0.1:{port}", f"[::1]:{port}"):
                ok = await http.fetch(
                    recycle, method="POST", headers={"Content-Type": "application/json", "Host": host},
                    body=json.dumps({"wait_seconds": 0}),
                )
                assert ok.code == 200, host
            for path in ("/api/explain/handoff/attest", "/api/explain/handoff/concept"):
                resp = await http.fetch(
                    base + path, method="POST", headers={"Content-Type": "application/json", "Host": "evil.example"},
                    body=b"{}", raise_error=False,
                )
                assert resp.code == 403, path

            # Assets: sensitive names rejected; active content forced to download.
            for name in (".env", "api_secret.txt"):
                resp = await http.fetch(base + f"/api/explain/asset/{name}", headers=_FETCH, raise_error=False)
                assert resp.code == 404 and b"hidden" not in resp.body, name
            for name in ("page.html", "app.js"):
                resp = await http.fetch(base + f"/api/explain/asset/{name}", headers=_FETCH)
                assert resp.headers["Content-Disposition"] == "attachment", name
                assert resp.headers["Content-Security-Policy"] == "sandbox; default-src 'none'"
                assert resp.headers["X-Content-Type-Options"] == "nosniff"
            png = await http.fetch(base + "/api/explain/asset/fig.png", headers=_FETCH)
            assert "Content-Disposition" not in png.headers

            # Config: merged validation happens BEFORE live set_model touches the running child.
            await rt.ensure_started()
            before_model = rt.config.model_alias
            bad_cfg = await http.fetch(
                base + "/api/explain/config", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"model_alias": "opus", "idle_timeout_s": -1}), raise_error=False,
            )
            assert bad_cfg.code == 400
            assert rt.config.model_alias == before_model and rt.status_snapshot()["resolved_model"] != "opus"

            # Ask: failed runner result never completes the job.
            failed = await http.fetch(
                base + "/api/explain/ask", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"turn_id": "turn-fail", "question": "q"}),
            )
            failed_body = json.loads(failed.body)
            assert failed_body["ok"] is False and failed_body["job"]["status"] == "failed"
            assert failed_body["result"] == "" and engine.get_job(failed_body["job"]["attempt_id"]).result is None
            runner_results.append({"ok": True, "result": "fine", "blocks": []})
            good = json.loads((await http.fetch(
                base + "/api/explain/ask", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"turn_id": "turn-ok", "question": "q"}),
            )).body)
            assert good["ok"] is True and good["job"]["status"] == "completed"

            # Note preview path validation.
            for bad_rel in ("../x.md", "/abs/x.md", "profile.md", "PROFILE.MD", "a\x00b.md", "a/../../b.md"):
                resp = await http.fetch(
                    base + "/api/explain/note/preview", method="POST", headers=_JSON_HEADERS,
                    body=json.dumps({"event_id": "ev-bad", "rel_path": bad_rel, "content": "# x"}), raise_error=False,
                )
                assert resp.code == 400, bad_rel
            assert "ev-bad" not in bundle._note_drafts
            good_prev = await http.fetch(
                base + "/api/explain/note/preview", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"event_id": "ev-ok", "rel_path": "notes/ok.md", "content": "# ok"}),
            )
            assert good_prev.code == 200

            # /ws/explain pump survives an idle initial subscription (TimeoutError) with keepalives.
            bundle._ws_keepalive_s = 0.05
            real_subscribe = engine.subscribe

            def flaky_subscribe(**kwargs):
                sub = real_subscribe(**kwargs)
                real_get = sub.get
                misses = [3]

                async def get(timeout=None):
                    if misses[0] > 0:
                        misses[0] -= 1
                        await asyncio.sleep(timeout or 0)
                        raise TimeoutError
                    return await real_get(timeout=timeout)

                sub.get = get
                return sub

            engine.subscribe = flaky_subscribe  # type: ignore[method-assign]
            sock = await websocket_connect(HTTPRequest(ws_base + "/ws/explain", headers={"Origin": _ORIGIN}))
            opened_sockets.append(sock)
            kinds: list[str] = []
            for _ in range(3):
                kinds.append(json.loads(await asyncio.wait_for(sock.read_message(), _TIMEOUT))["type"])
            assert kinds == ["ping", "ping", "ping"]
            seen: list[tuple[str, str]] = []
            for _ in range(20):
                msg = json.loads(await asyncio.wait_for(sock.read_message(), _TIMEOUT))
                seen.append((msg.get("type", ""), msg.get("reason", "")))
                if msg.get("type") == "explain_stream_refresh" and msg.get("reason") == "watch_sync":
                    break
            assert ("explain_stream_refresh", "watch_sync") in seen
            await http.fetch(
                base + "/api/explain/jobs", method="POST", headers=_JSON_HEADERS,
                body=json.dumps({"turn_id": "turn-ws-live"}),
            )
            live_types: list[str] = []
            for _ in range(40):
                msg = json.loads(await asyncio.wait_for(sock.read_message(), _TIMEOUT))
                live_types.append(msg["type"])
                if msg["type"] == "job_started":
                    break
            assert "job_started" in live_types
        await rt.close()

    asyncio.run(exercise())
    # State is serialized on the event loop and written from worker threads only.
    assert payload_threads and set(payload_threads) == {loop_thread[0]}
    assert write_threads and loop_thread[0] not in set(write_threads)


def test_explain_ws_requires_signed_cookie_on_serve_entrance_when_require_password_false(tmp_path: Path) -> None:
    """Red-team regression: /ws/explain must call auth.identify(), never bypass on serve_entrance when require_password=False."""
    docs = tmp_path / "docs"
    docs.mkdir()
    salt, digest = hash_password(_PASSWORD)
    config = WorkspaceConfig(
        docs_root=docs,
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        allowed_origins={_ORIGIN},
        require_password=False,
        password_salt=salt,
        password_hash=digest,
        cookie_secret="s" * 64,
    )
    engine = ExplainerEngine(tmp_path / "explain.sqlite3")
    bundle = ExplainerBundle(engine)
    app = create_workspace_app(config, bundles=(bundle,))
    app.settings["serve_entrance"] = True

    async def exercise() -> None:
        sockets = bind_sockets(0, address="127.0.0.1")
        port = sockets[0].getsockname()[1]
        server = HTTPServer(app)
        server.add_sockets(sockets)
        ws_url = f"ws://127.0.0.1:{port}/ws/explain"
        cookie = f"{app.settings['workspace_auth'].cookie_name}={app.settings['workspace_auth'].issue_cookie_value()}"
        try:
            unauth = await websocket_connect(HTTPRequest(
                ws_url, headers={"Origin": _ORIGIN, "Tailscale-User-Login": "peer@example.invalid"},
            ))
            assert await asyncio.wait_for(unauth.read_message(), _TIMEOUT) is None
            assert unauth.close_code == 4401

            authed = await websocket_connect(HTTPRequest(
                ws_url, headers={"Origin": _ORIGIN, "Tailscale-User-Login": "peer@example.invalid", "Cookie": cookie},
            ))
            first = json.loads(await asyncio.wait_for(authed.read_message(), _TIMEOUT))
            assert first["type"] == "explain_stream_refresh" and first["reason"] == "watch_sync"
            authed.close()
        finally:
            server.stop()
            await server.close_all_connections()
            close_workspace_app(app)

    asyncio.run(exercise())
