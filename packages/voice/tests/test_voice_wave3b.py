"""Targeted unit tests for Wave 3B Voice reductions: unified draft/approval authority, tail scanners, and bundle guards."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from tornado.httpclient import AsyncHTTPClient
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpcore.evidence import EvidenceStore
from mpvoice.bundle import VoiceBundle, build_copilot
from mpvoice.drafts import VoiceHub
from mpvoice.hub import (
    ApprovalIntent,
    ApprovalReject,
    PendingApproval,
    PreparedApproval,
    prepare_approval,
)
from mpvoice.sessions import SessionSnapshotter, _tail_pending_tool
from mpvoice.ws_server import VoiceBackends, VoiceRuntimeController
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig


def _make_approval(
    loop: asyncio.AbstractEventLoop,
    *,
    approval_id: str = "ap_1",
    sid: str = "sid-1",
    tool_name: str = "Read",
    tool_input: dict[str, Any] | None = None,
    tier: int = 1,
    now: float = 100.0,
    ttl: float = 60.0,
) -> PendingApproval:
    return PendingApproval(
        approval_id=approval_id,
        sid=sid,
        session_name="alpha",
        project="proj",
        tool_name=tool_name,
        tool_input=tool_input or {"file_path": "/work/a.py"},
        tier=tier,
        kind="workspace_read",
        reason="tier1:Read",
        summary="Read a.py",
        created_at=now,
        expires_at=now + ttl,
        future=loop.create_future(),
    )


def _make_stack(tmp_path: Path, *, clock=None, dispatcher=None):
    now = clock or (lambda: 100.0)
    drafts = VoiceHub(EvidenceStore(clock=now))
    copilot = build_copilot(drafts, claude_dir=None, workspace_root=tmp_path, tmux_socket="mp-test-none", grace_s=0.0)
    copilot._clock = now
    controller = VoiceRuntimeController(
        drafts,
        copilot,
        backends=VoiceBackends.unconfigured(),
        dispatcher=dispatcher,
    )
    return drafts, copilot, controller


def test_prepare_approval_validates_tier2_qa_and_decisions() -> None:
    async def run() -> None:
        loop = asyncio.get_running_loop()
        tier1 = _make_approval(loop, tool_name="Read", tier=1)
        tier2 = _make_approval(loop, approval_id="ap_2", tool_name="Bash", tier=2)
        qa = _make_approval(
            loop,
            approval_id="ap_q",
            tool_name="AskUserQuestion",
            tool_input={"questions": [{"question": "Ship it?", "header": "ship", "options": [{"label": "Yes"}]}]},
            tier=1,
        )

        # Bad decision
        rej = prepare_approval(ApprovalIntent(kind="tier1_approval", approval_id="ap_1", decision="maybe"), tier1)
        assert isinstance(rej, ApprovalReject) and rej.code == "invalid_decision"

        # Tier-2 explicit rejection
        rej2 = prepare_approval(ApprovalIntent(kind="tier1_approval", approval_id="ap_2", decision="allow"), tier2)
        assert isinstance(rej2, ApprovalReject) and rej2.code == "tier2_forbidden"

        # AskUserQuestion cannot be allowed via tier1_approval, but can be denied
        rej_q = prepare_approval(ApprovalIntent(kind="tier1_approval", approval_id="ap_q", decision="allow"), qa)
        assert isinstance(rej_q, ApprovalReject) and rej_q.code == "question_cannot_allow"
        deny_q = prepare_approval(
            ApprovalIntent(kind="tier1_approval", approval_id="ap_q", decision="deny", deny_message="later"), qa
        )
        assert isinstance(deny_q, PreparedApproval) and deny_q.action_kind == "tier1_deny" and deny_q.deny_message == "later"

        # AskUserQuestion normalized answer
        ans = prepare_approval(ApprovalIntent(kind="answer", approval_id="ap_q", answers={"ship": "Yes"}), qa)
        assert isinstance(ans, PreparedApproval) and ans.action_kind == "ask_user_answer"
        assert ans.updated_input is not None and ans.updated_input["answers"] == {"Ship it?": "Yes"}

        # Unmatched answer rejected
        bad_ans = prepare_approval(ApprovalIntent(kind="answer", approval_id="ap_q", answers={"other": "Yes"}), qa)
        assert isinstance(bad_ans, ApprovalReject) and bad_ans.code == "answers_unmatched"

    asyncio.run(run())


def test_generic_mismatched_claim_preserves_binding_and_approval_ttl_bound(tmp_path: Path) -> None:
    clock = [100.0]
    _drafts, copilot, controller = _make_stack(tmp_path, clock=lambda: clock[0])

    async def run() -> None:
        loop = asyncio.get_running_loop()
        qa = _make_approval(
            loop,
            approval_id="ap_q",
            tool_name="AskUserQuestion",
            tool_input={"questions": [{"question": "Run?", "header": "run", "options": [{"label": "Go"}]}]},
            now=100.0,
            ttl=15.0,
        )
        copilot.approvals[qa.approval_id] = qa

        # Stage via generic controller with ttl larger than approval remaining TTL; ledger TTL must be bounded.
        draft_id, readback = controller.stage_action(
            "answer",
            "ap_q",
            "Answer Run? with Go",
            {"answers": {"run": "Go"}},
            ttl_seconds=120.0,
            approval_id="ap_q",
        )
        assert readback["draft_id"] == draft_id
        # Private approval binding is NOT leaked into public snapshot.
        assert "updated_input" not in json.dumps(controller.hub.snapshot())

        # Mismatched target must fail without discarding the still-pending valid draft or its binding.
        mismatch = await controller.commit_action(draft_id, fresh_target_ref="wrong_target")
        assert mismatch == {
            "ok": False,
            "error": "draft_unavailable_or_target_mismatch",
            "draft_id": draft_id,
        }
        assert not qa.future.done()
        assert len(controller.hub.snapshot()["drafts"]) == 1

        # Subsequent claim with the matching target succeeds and resolves the future once.
        ok = await controller.commit_action(draft_id, fresh_target_ref="ap_q")
        assert ok["ok"] is True and ok["result"] == {"resolved": "ap_q"}
        assert qa.future.done()
        assert qa.future.result()["hookSpecificOutput"]["decision"] == {
            "behavior": "allow",
            "updatedInput": {"questions": qa.tool_input["questions"], "answers": {"Run?": "Go"}},
        }

        # Replay fails closed without touching the resolved future.
        replay = await controller.commit_action(draft_id, fresh_target_ref="ap_q")
        assert replay["ok"] is False and replay["error"] == "draft_unavailable_or_target_mismatch"

    asyncio.run(run())


def test_generic_approval_ttl_expires_when_approval_expires(tmp_path: Path) -> None:
    clock = [100.0]
    _drafts, copilot, controller = _make_stack(tmp_path, clock=lambda: clock[0])

    async def run() -> None:
        loop = asyncio.get_running_loop()
        item = _make_approval(loop, approval_id="ap_exp", now=100.0, ttl=10.0)
        copilot.approvals[item.approval_id] = item
        draft_id, _ = controller.stage_action(
            "tier1_approval",
            "ap_exp",
            "Allow Read",
            {},
            ttl_seconds=60.0,
            approval_id="ap_exp",
            approval_decision="allow",
        )
        clock[0] = 111.0
        res = await controller.commit_action(draft_id, fresh_target_ref="ap_exp")
        assert res["ok"] is False and res["error"] == "draft_unavailable_or_target_mismatch"
        assert not item.future.done()

    asyncio.run(run())


def test_copilot_cross_client_isolation_expiry_and_slot_compare(tmp_path: Path) -> None:
    clock = [100.0]
    _drafts, copilot, _controller = _make_stack(tmp_path, clock=lambda: clock[0])

    async def run() -> None:
        loop = asyncio.get_running_loop()
        item = _make_approval(loop, approval_id="ap_c1", now=100.0, ttl=30.0)
        copilot.approvals[item.approval_id] = item
        staged = copilot.stage_tier1_approval("ap_c1", "deny", deny_message="hold on", client_key="client-a")
        assert staged["ok"] is True
        draft_id = staged["draft"]["draft_id"]

        # Another client cannot commit client-a's draft.
        cross = await copilot.commit_action(draft_id, client_key="client-b")
        assert cross["ok"] is False and not item.future.done()

        # Verify slot clearing only clears the matching draft ID.
        copilot._clear_staged_slot("client-a", "other-id")
        assert "client-a" in copilot._staged

        # Committing from client-a resolves the future with interrupt=False preserved.
        committed = await copilot.commit_action(draft_id, client_key="client-a")
        assert committed["ok"] is True and committed["action_kind"] == "tier1_deny"
        assert item.future.result()["hookSpecificOutput"]["decision"] == {
            "behavior": "deny",
            "message": "hold on",
            "interrupt": False,
        }
        assert "client-a" not in copilot._staged

        # Stale/already-resolved approval cannot be staged or committed again.
        again = copilot.stage_tier1_approval("ap_c1", "allow", client_key="client-a")
        assert again["ok"] is False

    asyncio.run(run())


def test_copilot_commit_revalidates_resolved_approval_and_target_pid(tmp_path: Path) -> None:
    clock = [100.0]
    _drafts, copilot, _controller = _make_stack(tmp_path, clock=lambda: clock[0])

    async def run() -> None:
        loop = asyncio.get_running_loop()
        item = _make_approval(loop, approval_id="ap_gone", now=100.0, ttl=60.0)
        copilot.approvals[item.approval_id] = item
        staged = copilot.stage_tier1_approval("ap_gone", "allow", client_key="c1")
        draft_id = staged["draft"]["draft_id"]
        # Terminal resolves it before user confirms.
        item.resolved = True
        item.future.set_result({})
        res = await copilot.commit_action(draft_id, client_key="c1")
        assert res["ok"] is False
        # Future was resolved once and remains {}.
        assert item.future.result() == {}

        # Target PID drift on message commit must refuse delivery.
        delivered: list[Any] = []
        sess = {
            "sid": "sid-m",
            "name": "alpha",
            "state": "idle",
            "pid": 1001,
            "has_inbox": False,
            "pane_id": "%1",
            "pending_tool": "",
            "cwd": str(tmp_path),
        }
        copilot.snapshotter.resolve_session = lambda _q, **_kw: dict(sess)  # type: ignore[method-assign]
        copilot._deliverer.mode = "tmux"
        copilot._deliverer._deliver_pane = lambda *a, **kw: (delivered.append((a, kw)), {"transport": "tmux"})[1]  # type: ignore[assignment]
        msg_staged = copilot.stage_message("alpha", "hello", client_key="c1")
        assert msg_staged["ok"] is True
        sess["pid"] = 2002  # Process restarted between stage and commit.
        commit_msg = await copilot.commit_action(msg_staged["draft"]["draft_id"], client_key="c1")
        assert commit_msg["ok"] is False and delivered == []

    asyncio.run(run())


def test_tail_scanners_use_reverse_window_and_drop_partial_prefix(tmp_path: Path) -> None:
    claude_dir = tmp_path / "claude"
    project = claude_dir / "projects" / "-proj"
    project.mkdir(parents=True)
    sid = "22222222-aaaa-4bbb-8ccc-00000000000b"
    transcript = project / f"{sid}.jsonl"

    # Write > 128 KiB padding line so tail window cuts inside it (partial prefix must be dropped cleanly).
    pad_line = json.dumps({"type": "user", "message": {"content": "X" * 150_000}})
    lines = [
        pad_line,
        json.dumps({"type": "user", "message": {"content": "first real user turn"}}),
        json.dumps({"type": "user", "isSidechain": True, "message": {"content": "sidechain hidden"}}),
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "tu_done", "name": "Read", "input": {"file_path": "a.py"}},
            {"type": "tool_use", "id": "tu_open", "name": "Edit", "input": {"file_path": "b.py"}},
        ]}}),
        json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "tu_done", "content": "ok"},
        ]}}),
        json.dumps({"type": "user", "isMeta": True, "message": {"content": "meta notice"}}),
        json.dumps({"type": "assistant", "isApiErrorMessage": True, "message": {"content": "api error"}}),
    ]
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Pending tool ignores meta user row, answered tool_result, and API error assistant row -> finds Edit.
    assert _tail_pending_tool(str(transcript)) == "Edit"
    assert _tail_pending_tool(str(tmp_path / "missing.jsonl")) is None

    snap = SessionSnapshotter(claude_dir=claude_dir, workspace_root=tmp_path)
    turns = snap.read_recent_turns(sid, limit=10, max_chars=8000)
    texts = [t["text"] for t in turns]
    assert all("sidechain hidden" not in text for text in texts)
    assert any("first real user turn" in text for text in texts)
    assert snap.read_recent_turns("missing-sid") == []

    # Respect limit and max_chars caps.
    limited = snap.read_recent_turns(sid, limit=2, max_chars=8000)
    assert len(limited) == 2


def test_generic_http_validated_json_returns_400_on_malformed_or_extra_fields(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    config = WorkspaceConfig(
        docs_root=docs,
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        allowed_origins={"https://voice.example.invalid"},
        tmux_socket="mp-test-none",
    )
    bundle = VoiceBundle(VoiceHub(EvidenceStore()), workspace_root=docs)

    async def run() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        server = HTTPServer(app)
        sockets = bind_sockets(0, "127.0.0.1")
        server.add_sockets(sockets)
        base = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
        http = AsyncHTTPClient(force_instance=True)
        headers = {"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"}
        try:
            for path, body in (
                ("/api/voice/drafts", b"not json"),
                ("/api/voice/drafts", json.dumps({"kind": "message", "target_ref": "t", "summary": "s", "payload": {}, "extra": 1}).encode()),
                ("/api/voice/confirm", json.dumps({"draft_id": 123, "fresh_target_ref": "t"}).encode()),
                ("/api/voice/cancel", json.dumps({"draft_id": "d", "unexpected": True}).encode()),
            ):
                resp = await http.fetch(base + path, method="POST", body=body, headers=headers, raise_error=False)
                assert resp.code == 400, (path, body, resp.code)
        finally:
            http.close()
            server.stop()
            await server.close_all_connections()
            close_workspace_app(app)

    asyncio.run(run())
