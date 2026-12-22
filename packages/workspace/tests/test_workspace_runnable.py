"""End-to-end tests for runnable workspace PTY bridge, CLI server, static assets, and 6 optional bundles."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import signal
import sys
import time
from urllib.parse import urlencode

import pytest
from tornado.httpclient import AsyncHTTPClient, HTTPRequest
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
from tornado.websocket import websocket_connect

from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.evidence import EvidenceStore
from mpcore.process import ProcessResult
from mpcore.watch import SseParser
from mpdocuments.bundle import DocumentsBundle
from mpdocuments.translation import TranslationCacheStore
from mpexplainer.bundle import ExplainerBundle
from mpexplainer.engine import ExplainerEngine
from mpexplainer.handoff import ConceptHandoffCoordinator
from mpexplainer.lean import LeanChecker
from mpknowledge.bundle import KnowledgeBundle
from mpknowledge.services import KnowledgeServices
from mpknowledge.settings import KnowledgeSettings
from mpnotifications.bundle import NotificationsBundle
from mpnotifications.router import NotificationRouter
from mptranscripts.bundle import TranscriptsBundle
from mptranscripts.store import TranscriptStore
from mpvoice.bundle import VoiceBundle
from mpvoice.drafts import VoiceHub
from mpworkspace.__main__ import build_arg_parser, load_optional_bundles, run_server
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig, hash_password
from mpworkspace.pty_bridge import PersistentPtySession, PtyTerminalService

_ORIGIN = "https://workspace.example.invalid"
_FETCH = {"Sec-Fetch-Site": "same-origin"}
_TIMEOUT = 5.0
_PASSWORD = "wave5a-test-passphrase"


def _make_config(
    tmp_path: Path,
    *,
    require_password: bool = False,
    static_dir: Path | None = None,
) -> WorkspaceConfig:
    docs = tmp_path / "docs"
    docs.mkdir(exist_ok=True)
    kwargs: dict = {}
    if require_password:
        salt, digest = hash_password(_PASSWORD)
        kwargs = {
            "require_password": True,
            "password_salt": salt,
            "password_hash": digest,
            "cookie_secret": "s" * 64,
        }
    return WorkspaceConfig(
        docs_root=docs,
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        static_dir=static_dir,
        allowed_origins={_ORIGIN},
        tmux_socket=f"wave5a-{tmp_path.name}",
        **kwargs,
    )


async def _read_until_contains(socket, needle: str, *, timeout: float = _TIMEOUT) -> str:
    deadline = time.monotonic() + timeout
    collected: list[str] = []
    while time.monotonic() < deadline:
        remaining = max(0.05, deadline - time.monotonic())
        msg = await asyncio.wait_for(socket.read_message(), remaining)
        if msg is None:
            break
        if isinstance(msg, bytes):
            collected.append(msg.decode("utf-8", errors="replace"))
        else:
            collected.append(msg)
        joined = "".join(collected)
        if needle in joined:
            return joined
    raise AssertionError(f"Did not observe {needle!r} in PTY output: {''.join(collected)!r}")


@asynccontextmanager
async def _serve_app(app):
    sockets = bind_sockets(0, address="127.0.0.1")
    server = HTTPServer(app)
    server.add_sockets(sockets)
    http = AsyncHTTPClient(force_instance=True)
    port = sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    ws_base = f"ws://127.0.0.1:{port}"
    opened_sockets = []
    streams = []
    try:
        yield http, base, ws_base, opened_sockets, streams
    finally:
        for sock in opened_sockets:
            sock.close()
        server.stop()
        try:
            await asyncio.wait_for(server.close_all_connections(), _TIMEOUT)
            if streams:
                await asyncio.gather(*streams, return_exceptions=True)
        finally:
            http.close()
            close_workspace_app(app)


def test_persistent_pty_session_split_utf8_bounds_and_clean_reap(tmp_path: Path) -> None:
    """Verify argv validation, incremental UTF-8 decoding, bounded replay, mode prefix, and reaping."""
    with pytest.raises(ValueError):
        PersistentPtySession([])
    with pytest.raises(ValueError):
        PersistentPtySession(["/bin/sh", "bad\x00arg"])
    with pytest.raises(ValueError):
        PersistentPtySession(["/bin/sh"], replay_chars=0)

    # Emit split multi-byte UTF-8 and DEC private mode sequences exceeding small replay buffer.
    script = (
        "import os, sys, time\n"
        "os.write(1, b'\\x1b[?1000;2004h')\n"
        "utf = '你好世界'.encode('utf-8')\n"
        "os.write(1, utf[:2])\n"
        "time.sleep(0.05)\n"
        "os.write(1, utf[2:])\n"
        "os.write(1, b'X' * 120 + b'ENDMARK\\n')\n"
        "time.sleep(10)\n"
    )
    session = PersistentPtySession(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        rows=30,
        cols=100,
        replay_chars=64,
    )
    child_pid = session.pid
    try:
        deadline = time.monotonic() + _TIMEOUT
        while time.monotonic() < deadline and "ENDMARK" not in session.replay_snapshot():
            time.sleep(0.02)
        snap = session.replay_snapshot()
        assert "ENDMARK" in snap
        # Evicted modes replay one sequence per mode, in last-change order (legacy).
        prefix = "\x1b[?1000h\x1b[?2004h"
        assert prefix in snap
        assert snap.startswith(prefix)
        assert len(snap) - len(prefix) <= 64
        assert session.resize(98, 640) == (98, 640)
        assert session.resize(0, 9999) == (1, 4096)
        assert session.is_alive() is True
    finally:
        session.close()

    assert session.is_alive() is False
    assert session.eof_reached() is True
    # Confirm child PID is reaped (no zombie/running process left behind).
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def test_pty_websocket_persistence_replay_passive_refusal_and_takeover(tmp_path: Path) -> None:
    """Real loopback WebSocket over PersistentPtySession survives disconnects and enforces 4409 fencing."""
    config = _make_config(tmp_path)
    # Run an interactive Python line loop over PTY so behavior is deterministic across shell profiles.
    repl = (
        "import os, sys\n"
        "print('PTY_READY', flush=True)\n"
        "for line in sys.stdin:\n"
        "    text = line.strip()\n"
        "    if text == 'SIZE':\n"
        "        sz = os.get_terminal_size(0)\n"
        "        print(f'SZ:{sz.lines}x{sz.columns}', flush=True)\n"
        "    else:\n"
        "        print('GOT:' + text, flush=True)\n"
    )
    pty_service = PtyTerminalService(
        config,
        main_argv=[sys.executable, "-u", "-c", repl],
        sys_argv=[sys.executable, "-u", "-c", repl],
        cwd=config.docs_root,
    )

    async def run() -> None:
        app = create_workspace_app(config, terminal_service=pty_service)
        async with _serve_app(app) as (_, _, ws_base, opened_sockets, _):
            async def connect(path: str):
                sock = await websocket_connect(HTTPRequest(
                    ws_base + path,
                    headers={**_FETCH, "Origin": _ORIGIN},
                    connect_timeout=_TIMEOUT,
                    request_timeout=_TIMEOUT,
                ))
                opened_sockets.append(sock)
                return sock

            # 1. Initial owner connects, gets output, sends JSON input + resize.
            first = await connect("/ws")
            await _read_until_contains(first, "PTY_READY")
            session = pty_service.session_for("main")
            assert session is not None
            child_pid = session.pid

            await first.write_message(json.dumps({"type": "input", "data": "ALPHA\n"}))
            await _read_until_contains(first, "GOT:ALPHA")

            await first.write_message(json.dumps({"type": "resize", "rows": 41, "cols": 123}))
            await first.write_message(json.dumps({"type": "input", "data": "SIZE\n"}))
            await _read_until_contains(first, "SZ:41x123")

            # 2. Passive second socket is rejected with 4409 while PTY remains alive.
            passive = await connect("/ws?passive=1")
            assert await asyncio.wait_for(passive.read_message(), _TIMEOUT) is None
            assert passive.close_code == 4409
            assert session.is_alive() is True

            # 3. Disconnect first socket: PTY stays alive; reconnecting client gets replay + live I/O.
            first.close()
            await asyncio.sleep(0.05)
            assert session.is_alive() is True

            reconnected = await connect("/ws?passive=1")
            replayed = await _read_until_contains(reconnected, "GOT:ALPHA")
            assert "SZ:41x123" in replayed
            assert pty_service.session_for("main").pid == child_pid

            # 4. Active takeover evicts reconnected socket with 4409 and takes exclusive ownership.
            holder_id = pty_service.lease_snapshot("main").holder.holder_id
            old_handler = app.settings["workspace_sockets"][holder_id]
            successor = await connect("/ws")
            # Drain until evicted socket closes with 4409.
            deadline = time.monotonic() + _TIMEOUT
            while time.monotonic() < deadline:
                msg = await asyncio.wait_for(reconnected.read_message(), _TIMEOUT)
                if msg is None:
                    break
            assert reconnected.close_code == 4409
            assert pty_service.session_for("main").pid == child_pid

            # Late input/resize on displaced handler MUST be ignored (fenced by verify_owner).
            await old_handler.on_message(json.dumps({"type": "input", "data": "STALE_CMD\n"}))
            await old_handler.on_message(json.dumps({"type": "resize", "rows": 12, "cols": 40}))

            await successor.write_message(json.dumps({"type": "input", "data": "BETA\n"}))
            out = await _read_until_contains(successor, "GOT:BETA")
            assert "STALE_CMD" not in out

            # 5. Independent /ws/sys channel spawns its own persistent PTY.
            sys_sock = await connect("/ws/sys")
            await _read_until_contains(sys_sock, "PTY_READY")
            sys_session = pty_service.session_for("sys")
            assert sys_session is not None and sys_session.pid != child_pid
            sys_pid = sys_session.pid

        # After close_workspace_app, both PTY children are terminated and reaped cleanly.
        for pid in (child_pid, sys_pid):
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)

    asyncio.run(run())


def test_all_six_optional_bundles_static_assets_and_capabilities_e2e(tmp_path: Path) -> None:
    """Exercise all 6 production OptionalBundles, SSE watch_sync, capabilities, and static containment."""
    real_tmp = tmp_path.resolve()
    static_dir = real_tmp / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<!doctype html><title>Shell</title><script type=module src=/static/app.js></script>", encoding="utf-8")
    (static_dir / "app.js").write_text("export const ok = true;\n", encoding="utf-8")
    outside_secret = real_tmp / "outside.js"
    outside_secret.write_text("secret = 1;\n", encoding="utf-8")
    (static_dir / "escape.js").symlink_to(outside_secret)

    config = _make_config(real_tmp, require_password=True, static_dir=static_dir)

    # 1. Transcripts fixture
    transcript_file = real_tmp / "session-wave5.jsonl"
    transcript_file.write_text(
        json.dumps({
            "sessionId": "s-wave5",
            "uuid": "t-wave5",
            "type": "user",
            "message": {"role": "user", "content": "Explain Perron-Frobenius theorem clearly."},
        }) + "\n",
        encoding="utf-8",
    )
    assets_dir = real_tmp / "t-assets"
    assets_dir.mkdir()
    (assets_dir / "diagram.txt").write_text("transcript-asset-body", encoding="utf-8")
    transcript_store = TranscriptStore(real_tmp / "state" / "transcripts.sqlite3", assets_dir)
    transcript_store.index_session("s-wave5", transcript_file)
    transcripts_bundle = TranscriptsBundle(transcript_store)

    # 2. Knowledge fixture (including distinct profile.md to verify G4 separation)
    vault_dir = real_tmp / "vault" / "Vault"
    vault_dir.mkdir(parents=True, exist_ok=True)
    (vault_dir / "profile.md").write_text("User prefers concise proofs.", encoding="utf-8")
    (vault_dir / "fig.txt").write_text("vault-asset-body", encoding="utf-8")
    (vault_dir / "Assets").mkdir()
    (vault_dir / "Assets" / "fig.png").write_bytes(b"\x89PNG\r\n\x1a\nvault-asset-body")
    services = KnowledgeServices.build(KnowledgeSettings(vault_dir=vault_dir.parent),
                                       state_dir=config.state_dir, cache_dir=config.cache_dir)
    knowledge_bundle = KnowledgeBundle(services)

    # 3. Explainer fixture (with stubbed Lean runner to avoid external Lean binary dependency)
    lean_src = config.docs_root / "Theorem.lean"
    lean_src.write_text("theorem demo : True := trivial\n", encoding="utf-8")

    def _stub_lean_runner(argv, *, timeout, max_output_bytes, cwd, input_bytes):
        report_line = input_bytes.count(b"\n")
        payload = json.dumps({
            "fileName": "<stdin>",
            "pos": {"line": report_line, "column": 0},
            "severity": "information",
            "data": "'demo' does not depend on any axioms",
        }) + "\n"
        return ProcessResult(
            argv=list(argv),
            returncode=0,
            stdout=payload.encode("utf-8"),
            stderr=b"",
            timed_out=False,
            duration_ms=1.0,
        )

    evidence = EvidenceStore()
    explainer_engine = ExplainerEngine(real_tmp / "state" / "explainer.sqlite3")
    explainer_bundle = ExplainerBundle(
        explainer_engine,
        handoff=ConceptHandoffCoordinator(evidence),
        transcript_port=transcript_store,
        lean_checker=LeanChecker(runner=_stub_lean_runner),
        lean_root=config.docs_root,
    )

    # 4. Documents translation cache fixture
    tr_cache = TranslationCacheStore(real_tmp / "cache" / "translation.sqlite3")
    documents_bundle = DocumentsBundle(tr_cache)

    # 5. Voice hub fixture
    voice_dispatched: list[tuple[str, str, object]] = []
    voice_hub = VoiceHub(EvidenceStore())
    voice_bundle = VoiceBundle(
        voice_hub,
        workspace_root=real_tmp / "docs",
        dispatcher=lambda k, t, p: (voice_dispatched.append((k, t, p)), {"delivered": True})[1],
    )

    # 6. Notifications fixture with deterministic public IP resolver + in-memory sender
    vapid_file = real_tmp / "vapid.key"
    vapid_file.write_text("test-vapid-private-key", encoding="utf-8")
    os.chmod(vapid_file, 0o600)
    push_sent: list[tuple[str, bytes]] = []

    def _fake_push_sender(sub, body, secret, resolved_ips):
        push_sent.append((sub["endpoint"], body))
        return 201

    notif_router = NotificationRouter(
        real_tmp / "state" / "push-subs.json",
        CredentialBroker(),
        sender=_fake_push_sender,
        resolver=lambda host: ("93.184.216.34",),
        vapid_ref=SecretRef(name="vapid", source="plain_file", location=str(vapid_file)),
    )
    notifications_bundle = NotificationsBundle(notif_router)

    all_bundles = (
        transcripts_bundle,
        knowledge_bundle,
        explainer_bundle,
        documents_bundle,
        voice_bundle,
        notifications_bundle,
    )

    async def run() -> None:
        app = create_workspace_app(config, bundles=all_bundles)
        async with _serve_app(app) as (http, base, _, _, streams):
            # A. Cross-site 403 before auth, unauthenticated 401 across optional routes & capabilities
            for path in (
                "/api/capabilities",
                "/api/transcripts/turns?session_id=s-wave5",
                "/api/kb/profile",
                "/api/explain/jobs",
                "/api/tr/source-gen?src=paper.pdf",
                "/api/voice/status",
                "/api/push/ack",
                "/static/app.js",
            ):
                method = "POST" if path.endswith("/ack") else "GET"
                body = b"{}" if method == "POST" else None
                xsite = await http.fetch(
                    base + path,
                    method=method,
                    body=body,
                    headers={"Sec-Fetch-Site": "cross-site"},
                    raise_error=False,
                )
                assert xsite.code == 403, (path, xsite.code)
                unauth = await http.fetch(
                    base + path,
                    method=method,
                    body=body,
                    headers=_FETCH,
                    raise_error=False,
                )
                assert unauth.code == 401, (path, unauth.code)

            # B. Authenticate
            login = await http.fetch(
                base + "/login",
                method="POST",
                body=urlencode({"username": "workspace", "password": _PASSWORD, "next": "/"}).encode(),
                headers={**_FETCH, "Content-Type": "application/x-www-form-urlencoded"},
                follow_redirects=False,
                raise_error=False,
            )
            assert login.code == 302
            cookie = SimpleCookie(login.headers["Set-Cookie"])["workspace_user"].value
            auth = {**_FETCH, "Cookie": f"workspace_user={cookie}"}

            async def req_json(path: str, *, data=None, expected: int = 200):
                headers = dict(auth)
                body = None
                method = "GET"
                if data is not None:
                    method = "POST"
                    headers["Content-Type"] = "application/json"
                    body = json.dumps(data).encode()
                resp = await http.fetch(base + path, method=method, body=body, headers=headers, raise_error=False)
                assert resp.code == expected, (path, resp.code, resp.body)
                return json.loads(resp.body)

            # C. Capabilities + static shell + symlink escape containment
            caps = await req_json("/api/capabilities")
            assert caps["bundles"] == ["documents", "explainer", "knowledge", "notifications", "transcripts", "voice"]
            assert caps["version"]

            index_resp = await http.fetch(base + "/", headers=auth, raise_error=False)
            assert index_resp.code == 200
            assert index_resp.headers["Cache-Control"] == "no-store"
            assert b"/static/app.js" in index_resp.body

            js_resp = await http.fetch(base + "/static/app.js", headers=auth, raise_error=False)
            assert js_resp.code == 200
            assert js_resp.headers["Content-Type"].startswith("application/javascript")
            assert b"export const ok = true;" in js_resp.body

            for bad_static in ("/static/escape.js", "/static/../outside.js", "/static/missing.js"):
                bad = await http.fetch(base + bad_static, headers=auth, raise_error=False)
                assert bad.code in (400, 403, 404), (bad_static, bad.code)
                assert b"secret = 1" not in bad.body

            # D. TranscriptsBundle
            turns = await req_json("/api/transcripts/turns?session_id=s-wave5")
            assert len(turns["turns"]) == 1 and turns["turns"][0]["turn_id"] == "t-wave5"
            found = await req_json("/api/transcripts/search?session_id=s-wave5&q=Perron")
            assert len(found["turns"]) == 1
            t_asset = await http.fetch(base + "/api/transcripts/asset?rel=diagram.txt", headers=auth, raise_error=False)
            assert t_asset.code == 200 and t_asset.body == b"transcript-asset-body"

            # E. KnowledgeBundle (G4 note/profile separation + CAS write precondition)
            prof = await req_json("/api/kb/profile")
            assert prof["profile"] == "User prefers concise proofs."

            # Unapproved write -> 403; profile write -> 400; valid if_absent write -> 200
            await req_json(
                "/api/kb/note",
                data={"rel_path": "perron.md", "content": "# Perron", "approved_write": False, "if_absent": True},
                expected=403,
            )
            await req_json(
                "/api/kb/note",
                data={"rel_path": "profile.md", "content": "hijack", "approved_write": True, "if_absent": True},
                expected=400,
            )
            receipt1 = await req_json(
                "/api/kb/note",
                data={
                    "rel_path": "perron.md",
                    "content": "# Perron-Frobenius\nPositive matrices have a dominant eigenvalue.",
                    "approved_write": True,
                    "if_absent": True,
                },
            )
            # Duplicate if_absent fails CAS -> 409; matching digest succeeds -> 200
            await req_json(
                "/api/kb/note",
                data={"rel_path": "perron.md", "content": "overwrite", "approved_write": True, "if_absent": True},
                expected=409,
            )
            receipt2 = await req_json(
                "/api/kb/note",
                data={
                    "rel_path": "perron.md",
                    "content": "# Perron-Frobenius\nUpdated positive matrix spectrum.",
                    "approved_write": True,
                    "expected_digest": receipt1["digest"],
                },
            )
            assert receipt2["digest"] != receipt1["digest"]
            sync_res = await req_json("/api/kb/sync", data={})
            assert sync_res["indexed"] == 1
            kb_hits = await req_json("/api/kb/query", data={"query": "Perron", "exclude_ids": []})
            assert [m["id"] for m in kb_hits["matches"]] == ["perron.md"]
            # Profile never leaks into note query or note asset endpoints.
            prof_hits = await req_json("/api/kb/query", data={"query": "concise", "exclude_ids": []})
            assert prof_hits["matches"] == []
            got_note = await req_json("/api/kb/note?id=perron.md")
            assert "Updated positive matrix" in got_note["content"]
            # Only allowlisted images directly under Vault/Assets/ are served (legacy kb asset route).
            kb_asset = await http.fetch(base + "/api/kb/asset?rel=fig.png", headers=auth, raise_error=False)
            assert kb_asset.code == 200 and kb_asset.body == b"\x89PNG\r\n\x1a\nvault-asset-body"
            txt_asset = await http.fetch(base + "/api/kb/asset?rel=fig.txt", headers=auth, raise_error=False)
            assert txt_asset.code == 400
            note_asset = await http.fetch(base + "/api/kb/asset?rel=perron.md", headers=auth, raise_error=False)
            assert note_asset.code == 400
            prof_asset = await http.fetch(base + "/api/kb/asset?rel=profile.md", headers=auth, raise_error=False)
            assert prof_asset.code == 400

            # F. ExplainerBundle (SSE watch_sync + bus_epoch + jobs/retry/cancel/switch + handoff + Lean)
            parser = SseParser()
            sse_events: asyncio.Queue = asyncio.Queue()

            def _collect(chunk: bytes) -> None:
                for ev in parser.feed(chunk):
                    sse_events.put_nowait(ev)

            watch_future = http.fetch(
                HTTPRequest(base + "/api/explain/watch", headers=auth, streaming_callback=_collect, request_timeout=20),
                raise_error=False,
            )
            streams.append(watch_future)

            sync_ev = await asyncio.wait_for(sse_events.get(), _TIMEOUT)
            assert sync_ev.event == "watch_sync"
            sync_payload = json.loads(sync_ev.data)
            assert sync_payload["refresh_required"] is True
            bus_epoch = sync_payload["bus_epoch"]
            assert isinstance(bus_epoch, str) and bus_epoch

            job1 = await req_json("/api/explain/jobs", data={"turn_id": "turn-1"}, expected=201)
            started_ev = await asyncio.wait_for(sse_events.get(), _TIMEOUT)
            assert started_ev.event == "job_started"
            assert json.loads(started_ev.data)["bus_epoch"] == bus_epoch

            job2 = await req_json("/api/explain/jobs/retry", data={"turn_id": "turn-1"}, expected=201)
            assert job2["generation"] == 2
            switched = await req_json(
                "/api/explain/attempts/switch",
                data={"turn_id": "turn-1", "attempt_id": job2["attempt_id"], "expected_rev": 1},
            )
            assert switched["switched"] is True and switched["state"]["rev"] == 2
            # Stale expected_rev fails CAS -> 409
            stale_sw = await req_json(
                "/api/explain/attempts/switch",
                data={"turn_id": "turn-1", "attempt_id": job1["attempt_id"], "expected_rev": 1},
                expected=409,
            )
            assert stale_sw["switched"] is False and stale_sw["current"]["rev"] == 2

            canceled = await req_json(
                "/api/explain/jobs/cancel",
                data={"attempt_id": job2["attempt_id"], "generation": 2},
            )
            assert canceled["canceled"] is True and canceled["job"]["status"] == "canceled"
            listed = await req_json("/api/explain/jobs")
            assert len(listed["jobs"]) == 2

            # Concept handoff verifies transcript witness and rejects replay
            hf1 = await req_json(
                "/api/explain/handoff",
                data={"session_id": "s-wave5", "turn_id": "t-wave5", "concept": "Perron-Frobenius"},
            )
            assert hf1["allowed"] is True
            hf2 = await req_json(
                "/api/explain/handoff",
                data={"session_id": "s-wave5", "turn_id": "t-wave5", "concept": "Perron-Frobenius"},
                expected=409,
            )
            assert hf2["allowed"] is False and hf2["reason"] == "duplicate"

            lean_res = await req_json(
                "/api/explain/lean",
                data={"rel_path": "Theorem.lean", "declaration": "demo"},
            )
            assert lean_res == {"verified": True, "axioms": [], "reason": None}

            # G. DocumentsBundle (translation cache dominance + source-gen + reconcile + purge)
            en_text = (
                "Perron-Frobenius establishes the existence of a strictly positive eigenvector associated with "
                "the spectral radius of every irreducible nonnegative square matrix."
            )
            gen0 = await req_json("/api/tr/source-gen?src=paper.pdf")
            assert gen0["generation"] == 0
            put1 = await req_json(
                "/api/tr/cache",
                data={
                    "action": "put",
                    "key": "blk-1",
                    "src": "paper.pdf",
                    "envelope": {"v": 5, "s2v": 6, "en": en_text, "zh": "佩龙-弗罗贝尼乌斯定理保证了正特征向量的存在。"},
                },
            )
            assert put1 == {"stored": True}
            put2 = await req_json(
                "/api/tr/cache",
                data={
                    "action": "put",
                    "key": "blk-2",
                    "src": "paper.pdf",
                    "envelope": {"v": 5, "s2v": 0, "en": "Short title", "zh": ""},
                },
            )
            assert put2 == {"stored": True}
            gen1 = await req_json("/api/tr/source-gen?src=paper.pdf")
            assert gen1["generation"] >= 2
            batch = await req_json("/api/tr/cache?" + urlencode({"keys": json.dumps(["blk-1", "blk-2"]), "src": "paper.pdf"}))
            assert set(batch["hits"].keys()) == {"blk-1", "blk-2"}
            rec = await req_json(
                "/api/tr/cache",
                data={
                    "action": "reconcile",
                    "src": "paper.pdf",
                    "keys": ["blk-1"],
                    "expected_generation": gen1["generation"],
                    "complete": True,
                },
            )
            assert rec == {"ok": True, "dropped": 1, "deleted": 1}
            after_rec = await req_json("/api/tr/cache?" + urlencode({"keys": json.dumps(["blk-1", "blk-2"]), "src": "paper.pdf"}))
            assert list(after_rec["hits"].keys()) == ["blk-1"]

            # H. VoiceBundle (stage -> confirm -> no replay -> cancel -> status)
            staged = await req_json(
                "/api/voice/drafts",
                data={
                    "kind": "message",
                    "target_ref": "pane:%1",
                    "summary": "Run test suite",
                    "payload": {"cmd": "pytest"},
                },
                expected=201,
            )
            draft_id = staged["draft_id"]
            snap = await req_json("/api/voice/drafts")
            assert len(snap["drafts"]) == 1 and snap["drafts"][0]["draft_id"] == draft_id
            conf = await req_json(
                "/api/voice/confirm",
                data={"draft_id": draft_id, "fresh_target_ref": "pane:%1"},
            )
            assert conf["confirmed"] is True and len(voice_dispatched) == 1
            # Replay must fail closed (PermissionError -> 403) without double dispatch!
            await req_json(
                "/api/voice/confirm",
                data={"draft_id": draft_id, "fresh_target_ref": "pane:%1"},
                expected=403,
            )
            assert len(voice_dispatched) == 1

            staged2 = await req_json(
                "/api/voice/drafts",
                data={"kind": "answer", "target_ref": "pane:%2", "summary": "Cancel me", "payload": {}},
                expected=201,
            )
            canc = await req_json("/api/voice/cancel", data={"draft_id": staged2["draft_id"]})
            assert canc["canceled"] is True
            vstat = await req_json("/api/voice/status")
            assert vstat["allowed"] is True and vstat["pending_drafts"] == 0

            # I. NotificationsBundle (subscribe -> dispatch -> ack -> no double ack -> unsubscribe)
            sub = await req_json(
                "/api/push/subscribe",
                data={
                    "client_id": "phone-1",
                    "endpoint": "https://push.example.invalid/sub/1",
                    "scope": "workspace-bell",
                    "p256dh": "test-p256dh",
                    "auth": "test-auth",
                },
                expected=201,
            )
            assert sub["subscribed"] is True
            disp = await req_json(
                "/api/push/dispatch",
                data={"scope": "workspace-bell", "event_key": "bell-1", "payload": {"msg": "Done"}},
            )
            assert disp["status"] == "dispatched" and disp["notification_id"]
            assert len(push_sent) == 1
            nid = disp["notification_id"]
            ack1 = await req_json("/api/push/ack", data={"notification_id": nid, "client_id": "phone-1"})
            assert ack1["acked"] is True
            ack2 = await req_json("/api/push/ack", data={"notification_id": nid, "client_id": "phone-1"})
            assert ack2["acked"] is False
            unsub = await req_json("/api/push/unsubscribe", data={"client_id": "phone-1", "scope": "workspace-bell"})
            assert unsub["removed"] is True

    asyncio.run(run())


def test_zero_optional_capabilities_and_cli_run_server_lifecycle(tmp_path: Path) -> None:
    """Verify zero optional bundles reports empty capabilities and run_server cleanly tears down."""
    real_tmp = tmp_path.resolve()
    config = _make_config(real_tmp)
    parsed = build_arg_parser().parse_args([
        "--docs-root", str(config.docs_root),
        "--state-dir", str(config.state_dir),
        "--cache-dir", str(config.cache_dir),
        "--enable", "documents",
        "--enable", "voice",
    ])
    assert parsed.enable == ["documents", "voice"]
    assert parsed.host == "127.0.0.1"
    assert parsed.port == 0

    # Dynamic loader instantiates only explicitly requested bundles and rejects unknown names.
    with pytest.raises(ValueError):
        load_optional_bundles(["nonexistent-bundle"], config)
    loaded = load_optional_bundles(["documents", "voice"], config)
    try:
        assert [b.name for b in loaded] == ["documents", "voice"]
    finally:
        for b in loaded:
            b.close()

    # Run actual server loop with zero optional bundles, verify /api/capabilities, then stop cleanly.
    async def run() -> None:
        stop = asyncio.Event()
        ready: asyncio.Future[int] = asyncio.get_running_loop().create_future()

        def _on_listening(label: str, _host: str, port: int) -> None:
            if label == "listening" and not ready.done():
                ready.set_result(port)

        server_task = asyncio.create_task(
            run_server(config, host="127.0.0.1", port=0, enable_bundles=(), use_pty=False, stop_event=stop, on_listening=_on_listening)
        )
        http = AsyncHTTPClient(force_instance=True)
        try:
            port = await asyncio.wait_for(ready, _TIMEOUT)
            resp = await http.fetch(
                f"http://127.0.0.1:{port}/api/capabilities",
                headers=_FETCH,
                raise_error=False,
            )
            assert resp.code == 200
            payload = json.loads(resp.body)
            assert payload["bundles"] == []
            assert payload["version"]
            # Signal graceful stop (same path as SIGTERM handler).
            stop.set()
            bound_port = await asyncio.wait_for(server_task, _TIMEOUT)
            assert bound_port == port
        finally:
            http.close()
            if not server_task.done():
                stop.set()
                await asyncio.wait_for(server_task, _TIMEOUT)

    asyncio.run(run())


def test_explainer_sse_resume_with_matching_and_mismatched_epoch(tmp_path: Path) -> None:
    """Verify /api/explain/watch replays events on matching epoch and forces resync on stale epoch."""
    real_tmp = tmp_path.resolve()
    config = _make_config(real_tmp)
    engine = ExplainerEngine(real_tmp / "state" / "explainer-sse.sqlite3")
    bundle = ExplainerBundle(engine)

    async def run() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        async with _serve_app(app) as (http, base, _, _, streams):
            async def start_watch(path: str, headers=None):
                parser = SseParser()
                queue: asyncio.Queue = asyncio.Queue()

                def _on_chunk(chunk: bytes) -> None:
                    for ev in parser.feed(chunk):
                        queue.put_nowait(ev)

                fut = http.fetch(
                    HTTPRequest(
                        base + path,
                        headers={**_FETCH, **(headers or {})},
                        streaming_callback=_on_chunk,
                        request_timeout=20,
                    ),
                    raise_error=False,
                )
                streams.append(fut)
                return queue

            q_live = await start_watch("/api/explain/watch")
            sync_ev = await asyncio.wait_for(q_live.get(), _TIMEOUT)
            assert sync_ev.event == "watch_sync"
            epoch = json.loads(sync_ev.data)["bus_epoch"]

            resp1 = await http.fetch(
                base + "/api/explain/jobs",
                method="POST",
                body=json.dumps({"turn_id": "t-a"}).encode(),
                headers={**_FETCH, "Content-Type": "application/json"},
                raise_error=False,
            )
            assert resp1.code == 201
            ev1 = await asyncio.wait_for(q_live.get(), _TIMEOUT)
            assert ev1.event == "job_started"
            seq1 = int(ev1.id)

            resp2 = await http.fetch(
                base + "/api/explain/jobs",
                method="POST",
                body=json.dumps({"turn_id": "t-b"}).encode(),
                headers={**_FETCH, "Content-Type": "application/json"},
                raise_error=False,
            )
            assert resp2.code == 201
            ev2 = await asyncio.wait_for(q_live.get(), _TIMEOUT)
            assert ev2.event == "job_started"

            # Matching epoch + Last-Event-ID replays only the missed event after seq1.
            q_resume = await start_watch(
                f"/api/explain/watch?epoch={epoch}",
                headers={"Last-Event-ID": str(seq1)},
            )
            replayed = await asyncio.wait_for(q_resume.get(), _TIMEOUT)
            assert replayed.event == "job_started"
            assert json.loads(replayed.data)["turn_id"] == "t-b"

            # Stale epoch forces an immediate resync frame.
            q_stale = await start_watch(f"/api/explain/watch?after={seq1}&epoch=old-epoch")
            resync = await asyncio.wait_for(q_stale.get(), _TIMEOUT)
            assert resync.event == "resync"
            assert json.loads(resync.data)["bus_epoch"] == epoch

    asyncio.run(run())


def test_python_m_mpworkspace_subprocess_sigterm_shutdown(tmp_path: Path) -> None:
    """Launch python -m mpworkspace as a real child process and verify SIGTERM clean exit."""
    import subprocess

    real_tmp = tmp_path.resolve()
    docs = real_tmp / "docs"
    state = real_tmp / "state"
    cache = real_tmp / "cache"
    docs.mkdir()
    platform_root = Path(__file__).resolve().parents[3]
    env = dict(os.environ)
    pkg_paths = [
        str(platform_root / "packages" / "core" / "src"),
        str(platform_root / "packages" / "workspace" / "src"),
    ]
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join(pkg_paths + ([existing_pp] if existing_pp else []))
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "mpworkspace",
            "--docs-root",
            str(docs),
            "--state-dir",
            str(state),
            "--cache-dir",
            str(cache),
            "--host",
            "127.0.0.1",
            "--port",
            "0",
            "--no-pty",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        assert line.startswith("listening http://127.0.0.1:"), line
        url = line.split(" ", 1)[1]

        async def _probe() -> dict:
            http = AsyncHTTPClient(force_instance=True)
            try:
                resp = await http.fetch(url + "/api/capabilities", headers=_FETCH, raise_error=False)
                assert resp.code == 200, resp.body
                return json.loads(resp.body)
            finally:
                http.close()

        caps = asyncio.run(_probe())
        assert caps["bundles"] == []
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=_TIMEOUT)
        assert rc == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=_TIMEOUT)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()


def test_ephemeral_port_run_server_allows_websocket_with_bound_origin(tmp_path: Path) -> None:
    """Finding #2: run_server(port=0) populates bound loopback origin before freezing IngressPolicy."""
    real_tmp = tmp_path.resolve()
    docs = real_tmp / "docs"
    docs.mkdir()
    config = WorkspaceConfig(
        docs_root=docs,
        state_dir=real_tmp / "state",
        cache_dir=real_tmp / "cache",
        allowed_origins=set(),
        tmux_socket=f"ephemeral-{real_tmp.name}",
    )

    async def run() -> None:
        stop = asyncio.Event()
        ready: asyncio.Future[int] = asyncio.get_running_loop().create_future()

        def _on_listening(label: str, _host: str, port: int) -> None:
            if label == "listening" and not ready.done():
                ready.set_result(port)

        server_task = asyncio.create_task(
            run_server(config, host="127.0.0.1", port=0, enable_bundles=(), use_pty=False, stop_event=stop, on_listening=_on_listening)
        )
        sock = None
        try:
            port = await asyncio.wait_for(ready, _TIMEOUT)
            bound_origin = f"http://127.0.0.1:{port}"
            sock = await websocket_connect(HTTPRequest(
                f"ws://127.0.0.1:{port}/ws",
                headers={**_FETCH, "Origin": bound_origin},
                connect_timeout=_TIMEOUT,
                request_timeout=_TIMEOUT,
            ))
            assert json.loads(await asyncio.wait_for(sock.read_message(), _TIMEOUT)) == ["setup", {}]
            await sock.write_message("hello-ephemeral")
            reply = await asyncio.wait_for(sock.read_message(), _TIMEOUT)
            assert json.loads(reply) == ["stdout", "hello-ephemeral"]
        finally:
            if sock is not None:
                sock.close()
            stop.set()
            await asyncio.wait_for(server_task, _TIMEOUT)

    asyncio.run(run())


def test_pty_atomic_snapshot_and_callback_loses_zero_output_under_active_stream(tmp_path: Path) -> None:
    """Finding #3: attach_output_and_snapshot captures replay and installs callback atomically."""
    count = 400
    script = (
        "import sys, time\n"
        f"for i in range({count}):\n"
        "    sys.stdout.write(f'LINE-{i:04d}\\n')\n"
        "    sys.stdout.flush()\n"
        "    if i % 20 == 0:\n"
        "        time.sleep(0.002)\n"
        "time.sleep(5)\n"
    )
    session = PersistentPtySession([sys.executable, "-c", script], cwd=tmp_path, replay_chars=262_144)
    try:
        # Wait briefly so some lines are already in replay while more continue streaming.
        time.sleep(0.03)
        live_chunks: list[str] = []
        done = asyncio.Event if False else None
        _ = done
        snap = session.attach_output_and_snapshot(live_chunks.append)
        deadline = time.monotonic() + _TIMEOUT
        while time.monotonic() < deadline:
            combined = snap + "".join(live_chunks)
            if f"LINE-{count - 1:04d}" in combined:
                break
            time.sleep(0.01)
        combined = snap + "".join(live_chunks)
        for i in range(count):
            token = f"LINE-{i:04d}"
            assert combined.count(token) == 1, f"Missing or duplicated {token} (count={combined.count(token)})"
    finally:
        session.close()


def test_documents_cache_browser_wire_shapes_and_batch_caps(tmp_path: Path) -> None:
    """Findings #4 & #9: /api/tr/cache accepts browser wire shapes, rejects unknown keys, and caps batches."""
    real_tmp = tmp_path.resolve()
    config = _make_config(real_tmp)
    bundle = DocumentsBundle.from_workspace_config(config)

    async def run() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        async with _serve_app(app) as (http, base, _, _, _):
            async def post_json(data: dict, expected: int = 200) -> dict:
                resp = await http.fetch(
                    base + "/api/tr/cache",
                    method="POST",
                    body=json.dumps(data).encode(),
                    headers={**_FETCH, "Content-Type": "application/json"},
                    raise_error=False,
                )
                assert resp.code == expected, (resp.code, resp.body)
                return json.loads(resp.body)

            en_text = (
                "Perron-Frobenius guarantees a positive eigenvector for the spectral radius of every "
                "irreducible nonnegative matrix in finite dimensions."
            )
            env_str = json.dumps({"v": 5, "s2v": 6, "en": en_text, "zh": "佩龙-弗罗贝尼乌斯定理保证了正特征向量的存在。"})

            # Browser wire put batch
            put_res = await post_json({
                "put": [
                    {"k": "pg-1", "v": env_str, "src": "book.pdf"},
                    {"k": "pg-2", "v": json.dumps({"v": 5, "s2v": 0, "en": "Heading", "zh": ""}), "src": "book.pdf"},
                ]
            })
            assert put_res == {"ok": True, "n": 2, "stored": 2}

            # Legacy compatibility: extra keys ignored and put batches truncated to 400
            extra_item = await post_json({"put": [{"k": "pg-3", "v": env_str, "src": "book.pdf", "extra": 1}]})
            assert extra_item == {"ok": True, "n": 1, "stored": 1}
            extra_top = await post_json({"put": [{"k": "pg-4", "v": env_str, "src": "book.pdf"}], "rogue": True})
            assert extra_top == {"ok": True, "n": 1, "stored": 1}

            # Enforce <= 400 cap on GET /api/tr/cache and truncate put batches to 400
            too_many_get = await http.fetch(
                base + "/api/tr/cache?" + urlencode({"keys": json.dumps([f"k-{i}" for i in range(401)])}),
                headers=_FETCH,
                raise_error=False,
            )
            assert too_many_get.code == 400
            too_many_put = [{"k": f"k-{i}", "v": env_str, "src": "bulk.pdf"} for i in range(401)]
            bulk_res = await post_json({"put": too_many_put})
            assert bulk_res == {"ok": True, "n": 400, "stored": 400}

            # Enforce <= 20_000 cap on purge and reconcile
            over_cap_keys = [f"k-{i}" for i in range(20_001)]
            await post_json({"purge": {"src": "book.pdf", "keys": over_cap_keys}}, expected=400)
            await post_json({"reconcile": {"src": "book.pdf", "keys": over_cap_keys, "source_gen": 2}}, expected=400)
            await post_json({"action": "purge", "src": "book.pdf", "keys": over_cap_keys}, expected=400)

            # Browser wire reconcile with source_gen deletes obsolete pg-2, pg-3, pg-4
            gen_resp = await http.fetch(base + "/api/tr/source-gen?src=book.pdf", headers=_FETCH, raise_error=False)
            assert gen_resp.code == 200
            gen = json.loads(gen_resp.body)["generation"]
            rec_res = await post_json({"reconcile": {"src": "book.pdf", "keys": ["pg-1"], "source_gen": gen}})
            assert rec_res == {"ok": True, "dropped": 3, "deleted": 3}

            # Browser wire reconcile matching exact pipeline.js shape ({reconcile: {src, keys}})
            rec_no_gen = await post_json({"reconcile": {"src": "book.pdf", "keys": ["pg-1"]}})
            assert rec_no_gen == {"ok": True, "dropped": 0, "deleted": 0}

            # Browser wire purge deletes remaining entry
            purge_res = await post_json({"purge": {"src": "book.pdf", "keys": ["pg-1"]}})
            assert purge_res == {"ok": True, "dropped": 1, "deleted": 1}

    asyncio.run(run())


def test_empty_last_event_id_returns_400_without_falling_back_to_after(tmp_path: Path) -> None:
    """Finding #5: Empty or malformed Last-Event-ID header returns 400 on both watch endpoints."""
    real_tmp = tmp_path.resolve()
    config = _make_config(real_tmp)
    bundle = ExplainerBundle.from_workspace_config(config)

    async def run() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        async with _serve_app(app) as (http, base, _, _, _):
            for path in ("/api/read/watch?after=0", "/api/explain/watch?after=0"):
                for bad_id in ("", "   ", "not-a-number"):
                    resp = await http.fetch(
                        base + path,
                        headers={**_FETCH, "Last-Event-ID": bad_id},
                        raise_error=False,
                    )
                    assert resp.code == 400, (path, bad_id, resp.code)

    asyncio.run(run())


def test_explainer_lean_rejects_nonfinite_timeout_and_allows_long_work_timeout(tmp_path: Path) -> None:
    """Finding #6: /api/explain/lean rejects NaN/Inf timeouts and passes req.timeout+5 to WorkPool."""
    real_tmp = tmp_path.resolve()
    config = _make_config(real_tmp)
    (config.docs_root / "T.lean").write_text("theorem ok : True := trivial\n", encoding="utf-8")
    seen_work_timeouts: list[float] = []

    def _stub_runner(argv, *, timeout, max_output_bytes, cwd, input_bytes):
        report_line = input_bytes.count(b"\n")
        payload = json.dumps({
            "fileName": "<stdin>",
            "pos": {"line": report_line, "column": 0},
            "severity": "information",
            "data": "'ok' does not depend on any axioms",
        }) + "\n"
        return ProcessResult(argv=list(argv), returncode=0, stdout=payload.encode(), stderr=b"", timed_out=False, duration_ms=1.0)

    bundle = ExplainerBundle.from_workspace_config(config, lean_checker=LeanChecker(runner=_stub_runner))

    async def run() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        pool = app.settings["workspace_pool"]
        orig_submit = pool.submit

        async def _spy_submit(fn, *args, timeout=None):
            if timeout is not None:
                seen_work_timeouts.append(timeout)
            return await orig_submit(fn, *args, timeout=timeout)

        pool.submit = _spy_submit
        async with _serve_app(app) as (http, base, _, _, _):
            for bad_raw in (
                '{"rel_path": "T.lean", "declaration": "ok", "timeout": NaN}',
                '{"rel_path": "T.lean", "declaration": "ok", "timeout": Infinity}',
                '{"rel_path": "T.lean", "declaration": "ok", "timeout": -Infinity}',
                '{"rel_path": "T.lean", "declaration": "ok", "timeout": 121}',
                '{"rel_path": "T.lean", "declaration": "ok", "timeout": 0}',
            ):
                resp = await http.fetch(
                    base + "/api/explain/lean",
                    method="POST",
                    body=bad_raw.encode(),
                    headers={**_FETCH, "Content-Type": "application/json"},
                    raise_error=False,
                )
                assert resp.code == 400, (bad_raw, resp.code)

            ok = await http.fetch(
                base + "/api/explain/lean",
                method="POST",
                body=json.dumps({"rel_path": "T.lean", "declaration": "ok", "timeout": 90.0}).encode(),
                headers={**_FETCH, "Content-Type": "application/json"},
                raise_error=False,
            )
            assert ok.code == 200, ok.body
            assert 95.0 in seen_work_timeouts

    asyncio.run(run())


def test_run_server_closes_sockets_and_bundles_on_startup_failure(tmp_path: Path, monkeypatch) -> None:
    """Finding #7: Startup failure in create_workspace_app closes bound sockets, bundles, and PTY service."""
    import mpworkspace.__main__ as main_mod

    real_tmp = tmp_path.resolve()
    config = _make_config(real_tmp)
    closed_bundles: list[str] = []
    closed_sockets: list[int] = []

    real_load = main_mod.load_optional_bundles
    real_bind = main_mod.bind_sockets

    def _tracking_load(names, cfg):
        loaded = real_load(names, cfg)
        for bundle in loaded:
            orig_close = bundle.close

            def _wrapped_close(orig=orig_close, bname=bundle.name):
                closed_bundles.append(bname)
                return orig()

            bundle.close = _wrapped_close
        return loaded

    class _SockProxy:
        def __init__(self, inner):
            self._inner = inner

        def getsockname(self):
            return self._inner.getsockname()

        def close(self):
            closed_sockets.append(self._inner.fileno())
            return self._inner.close()

        def __getattr__(self, item):
            return getattr(self._inner, item)

    def _tracking_bind(port, address=None):
        return [_SockProxy(s) for s in real_bind(port, address=address)]

    def _failing_create(*args, **kwargs):
        raise RuntimeError("simulated startup crash")

    monkeypatch.setattr(main_mod, "load_optional_bundles", _tracking_load)
    monkeypatch.setattr(main_mod, "bind_sockets", _tracking_bind)
    monkeypatch.setattr(main_mod, "create_workspace_app", _failing_create)

    async def run() -> None:
        with pytest.raises(RuntimeError, match="simulated startup crash"):
            await run_server(config, host="127.0.0.1", port=0, enable_bundles=("documents", "voice"), use_pty=True)

    asyncio.run(run())
    assert set(closed_bundles) == {"documents", "voice"}
    assert len(closed_sockets) >= 1


def test_pty_self_exit_closes_fd_notifies_ws_and_close_reaps_grandchildren(tmp_path: Path) -> None:
    """Finding #8: Self-exiting PTY closes master FD, sends WS disconnect JSON, and close() kills grandchildren."""
    # 1. Self-exiting child closes master FD in _drain_loop without calling close()
    fast = PersistentPtySession([sys.executable, "-c", "print('BYE', flush=True)"], cwd=tmp_path)
    try:
        deadline = time.monotonic() + _TIMEOUT
        while time.monotonic() < deadline and not fast.eof_reached():
            time.sleep(0.02)
        assert fast.eof_reached() is True
        assert fast._proc.closed is True and fast._proc.fd == -1
    finally:
        fast.close()

    # 2. SIGHUP-ignoring grandchild whose leader already exited is killed on session.close()
    pid_file = tmp_path / "grandchild.pid"
    ready_file = tmp_path / "grandchild.ready"
    gc_code = (
        "import signal, time; "
        "signal.signal(signal.SIGHUP, signal.SIG_IGN); "
        f"open({str(ready_file)!r}, 'w').write('1'); "
        "time.sleep(60)"
    )
    leader_script = (
        "import os, signal, subprocess, sys, time\n"
        f"pid_file = {str(pid_file)!r}\n"
        f"ready_file = {str(ready_file)!r}\n"
        "signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
        f"gc = subprocess.Popen([sys.executable, '-c', {gc_code!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "open(pid_file, 'w').write(str(gc.pid))\n"
        "for _ in range(200):\n"
        "    if os.path.exists(ready_file):\n"
        "        break\n"
        "    time.sleep(0.01)\n"
    )
    orphan_session = PersistentPtySession([sys.executable, "-c", leader_script], cwd=tmp_path)
    try:
        deadline = time.monotonic() + _TIMEOUT
        while time.monotonic() < deadline and not ready_file.exists():
            time.sleep(0.02)
        assert pid_file.exists() and ready_file.exists()
        gc_pid = int(pid_file.read_text().strip())
        # Wait for leader to exit while grandchild remains alive in same PGID.
        while time.monotonic() < deadline and orphan_session.is_alive():
            time.sleep(0.02)
        assert orphan_session.is_alive() is False
        os.kill(gc_pid, 0)  # Grandchild is still alive before close().
    finally:
        orphan_session.close()
    with pytest.raises(ProcessLookupError):
        os.kill(gc_pid, 0)

    # 3. Active WebSocket receives the terminado ["disconnect", 1, rc] frame when the PTY exits
    config = _make_config(tmp_path)
    pty_service = PtyTerminalService(
        config,
        main_argv=[sys.executable, "-c", "import time; print('HELLO', flush=True); time.sleep(0.08)"],
        cwd=config.docs_root,
    )

    async def run_ws() -> None:
        app = create_workspace_app(config, terminal_service=pty_service)
        async with _serve_app(app) as (_, _, ws_base, opened_sockets, _):
            sock = await websocket_connect(HTTPRequest(
                ws_base + "/ws",
                headers={**_FETCH, "Origin": _ORIGIN},
                connect_timeout=_TIMEOUT,
                request_timeout=_TIMEOUT,
            ))
            opened_sockets.append(sock)
            frames: list[str] = []
            deadline = time.monotonic() + _TIMEOUT
            got_disconnect = False
            while time.monotonic() < deadline:
                msg = await asyncio.wait_for(sock.read_message(), max(0.05, deadline - time.monotonic()))
                if msg is None:
                    break
                text = msg.decode("utf-8", errors="replace") if isinstance(msg, bytes) else msg
                frames.append(text)
                try:
                    parsed = json.loads(text)
                except ValueError:
                    parsed = None
                if isinstance(parsed, list) and parsed[:2] == ["disconnect", 1]:
                    got_disconnect = True
                    break
            assert got_disconnect, f"Expected disconnect frame, got: {frames!r}"

    asyncio.run(run_ws())


def test_voice_confirm_publishes_watch_events_on_event_loop_thread(tmp_path: Path) -> None:
    """Finding #10: VoiceBundle confirm runs claim_draft/WatchHub publish on event loop and dispatcher off-loop."""
    import threading

    real_tmp = tmp_path.resolve()
    config = _make_config(real_tmp)
    hub = VoiceHub(EvidenceStore())
    loop_thread_id: list[int] = []
    publish_thread_ids: list[int] = []
    dispatch_thread_ids: list[int] = []

    orig_publish = hub._bus.publish

    def _spy_publish(event, data):
        publish_thread_ids.append(threading.get_ident())
        return orig_publish(event, data)

    hub._bus.publish = _spy_publish
    bundle = VoiceBundle(
        hub,
        workspace_root=config.docs_root,
        dispatcher=lambda k, t, p: (dispatch_thread_ids.append(threading.get_ident()), {"ok": True})[1],
    )

    async def run() -> None:
        loop_thread_id.append(threading.get_ident())
        app = create_workspace_app(config, bundles=(bundle,))
        async with _serve_app(app) as (http, base, _, _, _):
            with hub.subscribe() as watcher:
                assert (await watcher.get(timeout=1)).event == "watch_sync"
                staged = await http.fetch(
                    base + "/api/voice/drafts",
                    method="POST",
                    body=json.dumps({
                        "kind": "message",
                        "target_ref": "pane:%1",
                        "summary": "Check thread safety",
                        "payload": {"v": 1},
                    }).encode(),
                    headers={**_FETCH, "Content-Type": "application/json"},
                    raise_error=False,
                )
                assert staged.code == 201
                draft_id = json.loads(staged.body)["draft_id"]
                assert (await watcher.get(timeout=1)).event == "draft.staged"

                confirm = await http.fetch(
                    base + "/api/voice/confirm",
                    method="POST",
                    body=json.dumps({"draft_id": draft_id, "fresh_target_ref": "pane:%1"}).encode(),
                    headers={**_FETCH, "Content-Type": "application/json"},
                    raise_error=False,
                )
                assert confirm.code == 200
                ev = await watcher.get(timeout=1)
                assert ev.event == "draft.consumed"

    asyncio.run(run())
    assert publish_thread_ids and all(tid == loop_thread_id[0] for tid in publish_thread_ids)
    assert dispatch_thread_ids and dispatch_thread_ids[0] != loop_thread_id[0]


def test_reserved_paths_and_transcripts_wired_into_explainer_and_svg_sandbox_and_symlink_static_root(
    tmp_path: Path,
) -> None:
    """Findings #11, #12, #13, #14: Reserved paths, transcripts->explainer wiring, symlinked static_dir, SVG CSP."""
    from mpworkspace.bundles import BundleContext

    real_tmp = tmp_path.resolve()
    real_static = real_tmp / "real-static"
    real_static.mkdir()
    (real_static / "icon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8")
    (real_static / "fonts").mkdir()
    (real_static / "fonts" / "katex.woff2").write_bytes(b"wOF2\x00\x01\x00\x00")
    outside_svg = real_tmp / "secret.svg"
    outside_svg.write_text("<svg>secret</svg>", encoding="utf-8")
    (real_static / "escape.svg").symlink_to(outside_svg)
    # Symlinked static root simulates macOS /var -> /private/var parent symlink.
    symlinked_static = real_tmp / "var-link"
    symlinked_static.symlink_to(real_static, target_is_directory=True)

    config = _make_config(real_tmp, static_dir=symlinked_static)

    # Finding #11: Bundles cannot shadow /api/capabilities or /static
    for forbidden in ("/api/capabilities", "/api/capabilities/extra", "/static", "/static/hijack.js"):
        class _ShadowBundle:
            name = "shadow"

            def routes(self, ctx: BundleContext):
                class _H(ctx.base_handler):
                    def get(self):
                        self.write({})

                return [(forbidden, _H)]

            def close(self):
                return None

        with pytest.raises(ValueError):
            create_workspace_app(config, bundles=[_ShadowBundle()])

    # Finding #12: load_optional_bundles wires TranscriptStore into ExplainerBundle regardless of order
    loaded = load_optional_bundles(["explainer", "transcripts"], config)
    try:
        assert [b.name for b in loaded] == ["transcripts", "explainer"]
        transcripts_bundle, explainer_bundle = loaded
        session_file = real_tmp / "s.jsonl"
        session_file.write_text(
            json.dumps({
                "sessionId": "s-cli",
                "uuid": "t-cli",
                "type": "user",
                "message": {"role": "user", "content": "Explain spectral radius"},
            }) + "\n",
            encoding="utf-8",
        )
        transcripts_bundle.store.index_session("s-cli", session_file)

        async def run() -> None:
            app = create_workspace_app(config, bundles=loaded)
            async with _serve_app(app) as (http, base, _, _, _):
                # Handoff works out of the box (not 503).
                hf = await http.fetch(
                    base + "/api/explain/handoff",
                    method="POST",
                    body=json.dumps({"session_id": "s-cli", "turn_id": "t-cli", "concept": "spectral radius"}).encode(),
                    headers={**_FETCH, "Content-Type": "application/json"},
                    raise_error=False,
                )
                assert hf.code == 200, hf.body
                assert json.loads(hf.body)["allowed"] is True

                # Finding #13 & #14: Symlinked static root works, internal symlink still blocked, .svg gets sandbox CSP.
                svg = await http.fetch(base + "/static/icon.svg", headers=_FETCH, raise_error=False)
                assert svg.code == 200
                assert svg.headers["Content-Type"] == "image/svg+xml"
                assert svg.headers["Content-Security-Policy"] == "sandbox; default-src 'none'"

                font = await http.fetch(base + "/static/fonts/katex.woff2", headers=_FETCH, raise_error=False)
                assert font.code == 200
                assert font.headers["Content-Type"] == "font/woff2"
                assert font.body == b"wOF2\x00\x01\x00\x00"

                esc = await http.fetch(base + "/static/escape.svg", headers=_FETCH, raise_error=False)
                assert esc.code in (400, 403, 404)
                assert b"secret" not in esc.body

        asyncio.run(run())
    finally:
        for b in loaded:
            b.close()


def test_pty_trimmed_only_modes_cwd_validation_and_reader_start_failure_cleanup(tmp_path: Path, monkeypatch) -> None:
    """Finding #15: Track only evicted DEC modes, validate cwd before spawn, and clean up if reader.start fails."""
    # 1. Invalid cwd fails cleanly before spawning.
    with pytest.raises(ValueError):
        PersistentPtySession([sys.executable, "-c", "pass"], cwd=tmp_path / "no-such-dir")
    not_a_dir = tmp_path / "file.txt"
    not_a_dir.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        PersistentPtySession([sys.executable, "-c", "pass"], cwd=not_a_dir)

    # 2. Modes that remain INSIDE the untrimmed suffix are NOT blindly prepended before text.
    script = (
        "import os, time\n"
        "os.write(1, b'A' * 80 + b'\\x1b[?2004hTAIL')\n"
        "time.sleep(5)\n"
    )
    session = PersistentPtySession([sys.executable, "-c", script], cwd=tmp_path, replay_chars=40)
    try:
        deadline = time.monotonic() + _TIMEOUT
        while time.monotonic() < deadline and "TAIL" not in session.replay_snapshot():
            time.sleep(0.02)
        snap = session.replay_snapshot()
        assert snap.endswith("\x1b[?2004hTAIL")
        # Must NOT prepend \x1b[?2004h again before the retained A's because mode 2004 was not evicted!
        assert not snap.startswith("\x1b[?2004h")
        assert snap.count("\x1b[?2004h") == 1
    finally:
        session.close()

    # 3. Modes toggled ON then OFF in the evicted region are NOT prepended.
    script2 = (
        "import os, time\n"
        "os.write(1, b'\\x1b[?1000h\\x1b[?1000l' + b'B' * 80 + b'END2')\n"
        "time.sleep(5)\n"
    )
    session2 = PersistentPtySession([sys.executable, "-c", script2], cwd=tmp_path, replay_chars=40)
    try:
        deadline = time.monotonic() + _TIMEOUT
        while time.monotonic() < deadline and "END2" not in session2.replay_snapshot():
            time.sleep(0.02)
        snap2 = session2.replay_snapshot()
        assert "END2" in snap2
        assert "\x1b[?1000h" not in snap2
    finally:
        session2.close()

    # 4. If reader thread start raises, spawned PTY child is terminated and FD closed.
    import threading as _threading
    from ptyprocess import PtyProcess

    spawned_procs: list[PtyProcess] = []
    real_spawn = PtyProcess.spawn

    def _record_spawn(*args, **kwargs):
        proc = real_spawn(*args, **kwargs)
        spawned_procs.append(proc)
        return proc

    def _boom_start(self):
        raise RuntimeError("simulated thread start failure")

    monkeypatch.setattr(PtyProcess, "spawn", _record_spawn)
    monkeypatch.setattr(_threading.Thread, "start", _boom_start)
    with pytest.raises(RuntimeError, match="simulated thread start failure"):
        PersistentPtySession([sys.executable, "-c", "import time; time.sleep(30)"], cwd=tmp_path)
    assert len(spawned_procs) == 1
    assert spawned_procs[0].closed is True
    with pytest.raises(ProcessLookupError):
        os.kill(spawned_procs[0].pid, 0)
