"""Wave 8: transcripts are discovered under the Claude projects root and indexed on demand."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import time
from typing import Any

import pytest
from tornado.httpclient import AsyncHTTPClient
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpcore.evidence import EvidenceStore
from mpexplainer.handoff import ConceptHandoffCoordinator
from mptranscripts.bundle import TranscriptsBundle
from mptranscripts.inbox import InboxError, deliver_inbox_message, verify_inbox_registration
from mptranscripts.sessions import SessionLocator, encode_project_dir
from mptranscripts.store import TranscriptStore
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig

SID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
OTHER = "aaaaaaaa-bbbb-4ccc-8ddd-ffffffffffff"
_PNG = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()


class _Config(WorkspaceConfig):
    bundle_settings: dict[str, Any] = {}


def _write(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def _fixture(claude: Path, explain_cwd: Path) -> None:
    project = claude / "projects" / encode_project_dir("/work/proj")
    _write(project / f"{SID}.jsonl", [
        {"type": "user", "uuid": "u-1", "sessionId": SID, "cwd": "/work/proj",
         "message": {"role": "user", "content": "Explain Heine-Borel compactness."}},
        {"type": "assistant", "uuid": "a-1", "sessionId": SID, "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "recall"},
            {"type": "tool_use", "id": "tu-1", "name": "Read", "input": {"file_path": "/work/proj/notes.tex"}},
        ]}},
        {"type": "user", "uuid": "u-2", "sessionId": SID, "toolUseResult": {"agentId": "ab12cd"},
         "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu-1", "content": [
             {"type": "text", "text": "file body"},
             {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": _PNG}}]}]}},
        {"type": "assistant", "uuid": "a-2", "sessionId": SID,
         "message": {"role": "assistant", "content": [{"type": "text", "text": "Closed and bounded."}]}},
        {"type": "summary", "customTitle": "Compactness"},
    ])
    _write(project / SID / "subagents" / "agent-ab12cd.jsonl", [
        {"type": "user", "uuid": "s-1", "isSidechain": True, "message": {"role": "user", "content": "Check the proof"}},
    ])
    # The explainer's own private session is never listed or readable.
    _write(claude / "projects" / encode_project_dir(str(explain_cwd)) / f"{OTHER}.jsonl", [
        {"type": "user", "uuid": "x-1", "sessionId": OTHER, "cwd": str(explain_cwd),
         "message": {"role": "user", "content": "private explainer turn"}},
    ])


def _config(tmp: Path) -> _Config:
    tmp = tmp.resolve()
    for name in ("docs", "state", "cache"):
        (tmp / name).mkdir(exist_ok=True)
    _fixture(tmp / "claude", tmp / "cache" / "explain-cwd")
    return _Config(docs_root=tmp / "docs", state_dir=tmp / "state", cache_dir=tmp / "cache",
                   bundle_settings={"transcripts": {"claude_config_dir": str(tmp / "claude")}})


def test_locator_lists_sessions_and_hides_the_explainer_cwd(tmp_path: Path) -> None:
    config = _config(tmp_path)
    bundle = TranscriptsBundle.from_workspace_config(config)
    try:
        sessions = bundle.store.list_sessions(10)
        assert [s["sid"] for s in sessions] == [SID]
        assert sessions[0]["title"] == "Compactness" and sessions[0]["project_cwd"] == "/work/proj"
        assert bundle.store.locator.find_session_file(OTHER) is None
        assert bundle.store.locator.find_session_file(OTHER, include_excluded=True) is not None
    finally:
        bundle.close()


def test_on_demand_index_makes_handoff_verification_work(tmp_path: Path) -> None:
    config = _config(tmp_path)
    bundle = TranscriptsBundle.from_workspace_config(config)
    try:
        # No explicit index_session call: the lookup discovers and indexes the transcript itself.
        turns = bundle.store.get_turns(SID, turn_id="u-1")
        assert len(turns) == 1 and turns[0].verified is True
        coordinator = ConceptHandoffCoordinator(EvidenceStore())
        ticket = coordinator.authorize_from_transcript(bundle.store, SID, "u-1", "Heine-Borel")
        assert ticket is not None
        # Negative control: an assistant turn or absent concept is never authorized.
        assert coordinator.authorize_from_transcript(bundle.store, SID, "a-2", "bounded") is None
        assert coordinator.authorize_from_transcript(bundle.store, SID, "u-1", "Banach") is None
        # Appended turns are picked up incrementally.
        path = bundle.store.locator.find_session_file(SID)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "user", "uuid": "u-3", "sessionId": SID,
                                     "message": {"role": "user", "content": "And Bolzano-Weierstrass?"}}) + "\n")
        assert bundle.store.get_turns(SID, turn_id="u-3")[0].verified is True
        assert bundle.store.search_turns(SID, "Bolzano")[0].turn_id == "u-3"
        assert bundle.store.warm_index(limit=5) == {"indexed": 1, "failed": 0}
        # recent_assistant_texts catches up inline, skips sidechain assistant records, and respects bounds.
        assert bundle.store.recent_assistant_texts(SID) == ["Closed and bounded."]
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "assistant", "uuid": "a-side", "sessionId": SID, "isSidechain": True,
                                     "message": {"role": "assistant", "content": [{"type": "text", "text": "hidden"}]}}) + "\n")
            handle.write(json.dumps({"type": "assistant", "uuid": "a-3", "sessionId": SID,
                                     "message": {"role": "assistant", "content": [{"type": "text", "text": "$\\Delta z=z_2-z_3$"}]}}) + "\n")
        assert bundle.store.recent_assistant_texts(SID) == ["Closed and bounded.", "$\\Delta z=z_2-z_3$"]
        assert bundle.store.recent_assistant_texts(SID, limit=1) == ["$\\Delta z=z_2-z_3$"]
        assert bundle.store.recent_assistant_texts(SID, max_chars=20) == ["$\\Delta z=z_2-z_3$"]
        # Cold gap larger than max_catchup_bytes returns None instead of blocking inline.
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "file-history-snapshot", "payload": "x" * 2048}) + "\n")
        assert bundle.store.recent_assistant_texts(SID, max_catchup_bytes=512) is None
    finally:
        bundle.close()


def test_legacy_transcript_turns_route_pairs_tools_and_serves_assets(tmp_path: Path) -> None:
    config = _config(tmp_path)
    bundle = TranscriptsBundle.from_workspace_config(config)

    async def exercise() -> None:
        socks = bind_sockets(0, address="127.0.0.1")
        port = socks[0].getsockname()[1]
        config.allowed_origins.add(f"http://127.0.0.1:{port}")
        app = create_workspace_app(config, bundles=(bundle,))
        server = HTTPServer(app)
        server.add_sockets(socks)
        http = AsyncHTTPClient(force_instance=True)
        base = f"http://127.0.0.1:{port}"
        headers = {"Sec-Fetch-Site": "same-origin"}
        try:
            resp = await http.fetch(f"{base}/api/transcript/turns?sid={SID}", headers=headers)
            page = json.loads(resp.body)
            assert page["total"] == 4 and page["session"]["title"] == "Compactness"
            assert [t["role"] for t in page["paired_turns"]] == ["user", "assistant"]
            tool = next(b for b in page["paired_turns"][1]["blocks"] if b["type"] == "tool_use")
            assert tool["result"]["text"] == "file body" and tool["subagent"]["agent_id"] == "ab12cd"
            image = tool["result"]["images"][0]
            assert image["url"] == f"/api/transcript/asset/{image['filename']}"
            asset = await http.fetch(base + image["url"], headers=headers)
            assert asset.body == base64.b64decode(_PNG) and asset.headers["Content-Type"] == "image/png"
            assert asset.headers["Cache-Control"] == "private, max-age=86400"
            assert asset.headers["X-Content-Type-Options"] == "nosniff"
            assert asset.headers["Content-Security-Policy"] == "sandbox; default-src 'none'"
            arbitrary = config.state_dir / "transcript-assets" / "asset.svg"
            arbitrary.write_text("<svg/>", encoding="utf-8")
            plural = await http.fetch(base + "/api/transcripts/asset?rel=asset.svg", headers=headers)
            assert plural.body == b"<svg/>" and plural.headers["Content-Type"] == "image/svg+xml"
            assert plural.headers["Cache-Control"] == "no-store"
            assert plural.headers["Content-Security-Policy"] == "sandbox; default-src 'none'"
            singular = await http.fetch(base + "/api/transcript/asset/asset.svg", headers=headers, raise_error=False)
            assert singular.code == 404
            assert page["subagents"] == [{**page["subagents"][0], "agent_id": "ab12cd", "preview": "Check the proof"}]
            sub = json.loads((await http.fetch(f"{base}/api/transcript/turns?sid={SID}&agent_id=ab12cd",
                                               headers=headers)).body)
            assert sub["total"] == 1 and sub["turns"][0]["blocks"][0]["text"] == "Check the proof"
            hits = json.loads((await http.fetch(f"{base}/api/transcript/turns?sid={SID}&q=bounded",
                                                headers=headers)).body)
            assert [t["uuid"] for t in hits["turns"]] == ["a-2"]
            missing = await http.fetch(f"{base}/api/transcript/turns?sid={OTHER}", headers=headers, raise_error=False)
            assert missing.code == 404
            bad = await http.fetch(f"{base}/api/transcript/turns", headers=headers, raise_error=False)
            assert bad.code == 400
        finally:
            server.stop()
            await asyncio.wait_for(server.close_all_connections(), 5)
            http.close()
            close_workspace_app(app)

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()


def test_store_without_locator_keeps_explicit_registration(tmp_path: Path) -> None:
    jsonl = tmp_path / "s.jsonl"
    _write(jsonl, [{"type": "user", "uuid": "u", "sessionId": "s", "message": {"role": "user", "content": "hi"}}])
    store = TranscriptStore(tmp_path / "t.db", tmp_path)
    try:
        assert store.refresh("s") is False
        store.index_session("s", jsonl)
        assert store.list_sessions()[0]["sid"] == "s"
    finally:
        store.close()


def test_live_roster_ignores_dead_pids_and_inbox_refuses_unverified_receivers(tmp_path: Path) -> None:
    claude = tmp_path / "claude"
    sessions = claude / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "999999.json").write_text(json.dumps({"pid": 999999, "sessionId": SID}))
    (sessions / f"{os.getpid()}.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": SID,
                                                             "messagingSocketPath": "/nonexistent.sock"}))
    locator = SessionLocator(claude / "projects", claude)
    live = locator.live_sessions_map(force=True)
    assert live[SID]["pid"] == os.getpid()
    with pytest.raises(InboxError, match="inbox_socket_unavailable"):
        verify_inbox_registration(claude, live[SID])
    with pytest.raises(InboxError, match="inbox_target_pid_invalid"):
        deliver_inbox_message(claude, {"pid": -1, "sessionId": SID}, "hello", "00000000-0000-4000-8000-000000000000")
    with pytest.raises(InboxError, match="inbox_message_empty"):
        deliver_inbox_message(claude, live[SID], " ", "00000000-0000-4000-8000-000000000000")


def test_locator_list_sessions_pins_live_sessions_ahead_of_newer_offline_sessions(tmp_path: Path) -> None:
    claude = tmp_path / "claude"
    sessions_dir = claude / "sessions"
    sessions_dir.mkdir(parents=True)
    live_sid = "11111111-2222-4333-8444-555555555555"
    offline_sid = "66666666-7777-4888-8999-aaaaaaaaaaaa"
    proj_dir = claude / "projects" / encode_project_dir("/work/liveproj")
    _write(proj_dir / f"{live_sid}.jsonl", [
        {"type": "user", "uuid": "u-1", "sessionId": live_sid, "cwd": "/work/liveproj", "message": {"role": "user", "content": "hi"}},
        {"type": "summary", "customTitle": "Live Older"},
    ])
    _write(proj_dir / f"{offline_sid}.jsonl", [
        {"type": "user", "uuid": "u-2", "sessionId": offline_sid, "cwd": "/work/liveproj", "message": {"role": "user", "content": "hi"}},
        {"type": "summary", "customTitle": "Offline Newer"},
    ])
    now = time.time()
    os.utime(proj_dir / f"{live_sid}.jsonl", (now - 3600, now - 3600))
    os.utime(proj_dir / f"{offline_sid}.jsonl", (now - 5, now - 5))
    (sessions_dir / f"{os.getpid()}.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": live_sid}))
    locator = SessionLocator(claude / "projects", claude)
    items = locator.list_sessions(limit=10)
    assert [it["sid"] for it in items] == [live_sid, offline_sid]
    assert items[0]["live"] is True and items[1]["live"] is False



def test_transcripts_bundle_falls_back_to_config_sessions_root_and_matches_preview_files(tmp_path: Path) -> None:
    tmp = tmp_path.resolve()
    docs = tmp / "docs"
    paper = docs / "sub" / "paper.tex"
    other_file = docs / "other.tex"
    paper.parent.mkdir(parents=True)
    paper.write_text("\\section{Intro}\n", encoding="utf-8")
    other_file.write_text("other\n", encoding="utf-8")
    claude = tmp / "claude"
    sessions_root = claude / "projects"
    proj = sessions_root / encode_project_dir(str(paper.parent))
    _write(proj / f"{SID}.jsonl", [
        {"type": "user", "uuid": "u-1", "sessionId": SID, "cwd": str(paper.parent),
         "message": {"role": "user", "content": "Review paper.tex"}},
        {"type": "assistant", "uuid": "a-1", "sessionId": SID, "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "tu-1", "name": "Read", "input": {"file_path": str(paper)}},
        ]}},
    ])
    # Unrelated session in another directory must NOT be matched for paper.tex
    other_proj = sessions_root / encode_project_dir(str(tmp / "unrelated"))
    _write(other_proj / f"{OTHER}.jsonl", [
        {"type": "user", "uuid": "u-9", "sessionId": OTHER, "cwd": str(tmp / "unrelated"),
         "message": {"role": "user", "content": "Unrelated chat"}},
    ])
    # Empty bundle_settings.transcripts falls back to config.sessions_root
    cfg = WorkspaceConfig(
        docs_root=docs, state_dir=tmp / "state", cache_dir=tmp / "cache",
        sessions_root=sessions_root,
    )
    bundle = TranscriptsBundle.from_workspace_config(cfg)
    try:
        assert bundle.store.locator is not None and bundle.view is not None
        assert bundle.store.match(paper) == (SID,)
        assert bundle.store.match(other_file) == ()
        matched = bundle.store.match_preview_sessions(paper, workspace_root=docs)
        assert matched["recommended_sid"] == SID
        assert len(matched["candidates"]) == 1 and matched["candidates"][0]["reason"] == "file_evidence"
    finally:
        bundle.close()


def test_s09_locate_tool_use_prompt_enforces_human_interactive_policy_and_blocks_chain_skipping(tmp_path: Path) -> None:
    """S-09: locate_tool_use_prompt enforces HUMAN_INTERACTIVE_POLICY gates and rejects chain-skipping/ambiguity/cycles."""
    from mptranscripts.attribution import locate_tool_use_prompt

    tool = "mcp__ConceptExplain__handoff_concept_question"

    def _tool_block(tid: str = "tu-1", name: str = tool) -> list[dict[str, Any]]:
        return [{"type": "tool_use", "id": tid, "name": name, "input": {}}]

    # Positive control: valid interactive human turn -> allowlisted attachment -> assistant tool_use.
    valid = tmp_path / "valid.jsonl"
    _write(valid, [
        {"type": "assistant", "uuid": "a-0", "sessionId": SID,
         "message": {"role": "assistant", "content": "Earlier we proved Bolzano-Weierstrass."}},
        {"type": "user", "uuid": "u-1", "parentUuid": "a-0", "sessionId": SID, "promptId": "p-1",
         "origin": {"kind": "human"},
         "message": {"role": "user", "content": "What is a compact operator?"}},
        {"type": "attachment", "uuid": "att-1", "parentUuid": "u-1", "sessionId": SID,
         "attachment": {"type": "environment"}},
        {"type": "assistant", "uuid": "a-1", "parentUuid": "att-1", "sessionId": SID,
         "message": {"role": "assistant", "content": _tool_block()}},
    ])
    hit = locate_tool_use_prompt(valid, "tu-1", session_id=SID, prompt_id="p-1", tool_name=tool)
    assert hit is not None and hit.turn_uuid == "u-1" and hit.prompt == "What is a compact operator?"
    assert "Bolzano-Weierstrass" in hit.prior_context

    # Negative controls: every HUMAN_INTERACTIVE_POLICY gate must fail closed (return None).
    cases: dict[str, list[dict[str, Any]]] = {
        "missing_origin": [
            {"type": "user", "uuid": "u-1", "sessionId": SID, "promptId": "p-1",
             "message": {"role": "user", "content": "What is a ring?"}},
            {"type": "assistant", "uuid": "a-1", "parentUuid": "u-1", "sessionId": SID,
             "message": {"role": "assistant", "content": _tool_block()}},
        ],
        "non_human_origin": [
            {"type": "user", "uuid": "u-1", "sessionId": SID, "promptId": "p-1",
             "origin": {"kind": "task-notification"},
             "message": {"role": "user", "content": "What is a ring?"}},
            {"type": "assistant", "uuid": "a-1", "parentUuid": "u-1", "sessionId": SID,
             "message": {"role": "assistant", "content": _tool_block()}},
        ],
        "denied_prompt_source": [
            {"type": "user", "uuid": "u-1", "sessionId": SID, "promptId": "p-1",
             "origin": {"kind": "human"}, "promptSource": "sdk",
             "message": {"role": "user", "content": "What is a ring?"}},
            {"type": "assistant", "uuid": "a-1", "parentUuid": "u-1", "sessionId": SID,
             "message": {"role": "assistant", "content": _tool_block()}},
        ],
        "denied_turn_origin": [
            {"type": "user", "uuid": "u-1", "sessionId": SID, "promptId": "p-1",
             "origin": {"kind": "human"}, "turnOrigin": "cron",
             "message": {"role": "user", "content": "What is a ring?"}},
            {"type": "assistant", "uuid": "a-1", "parentUuid": "u-1", "sessionId": SID,
             "message": {"role": "assistant", "content": _tool_block()}},
        ],
        "agent_id_on_user": [
            {"type": "user", "uuid": "u-1", "sessionId": SID, "promptId": "p-1",
             "origin": {"kind": "human"}, "agentId": "sub-1",
             "message": {"role": "user", "content": "What is a ring?"}},
            {"type": "assistant", "uuid": "a-1", "parentUuid": "u-1", "sessionId": SID,
             "message": {"role": "assistant", "content": _tool_block()}},
        ],
        "missing_prompt_id": [
            {"type": "user", "uuid": "u-1", "sessionId": SID, "origin": {"kind": "human"},
             "message": {"role": "user", "content": "What is a ring?"}},
            {"type": "assistant", "uuid": "a-1", "parentUuid": "u-1", "sessionId": SID,
             "message": {"role": "assistant", "content": _tool_block()}},
        ],
        "duplicate_uuid": [
            {"type": "user", "uuid": "u-1", "sessionId": SID, "promptId": "p-1", "origin": {"kind": "human"},
             "message": {"role": "user", "content": "Original"}},
            {"type": "user", "uuid": "u-1", "sessionId": SID, "promptId": "p-1", "origin": {"kind": "human"},
             "message": {"role": "user", "content": "Duplicate"}},
            {"type": "assistant", "uuid": "a-1", "parentUuid": "u-1", "sessionId": SID,
             "message": {"role": "assistant", "content": _tool_block()}},
        ],
        "duplicate_tool_use_id": [
            {"type": "user", "uuid": "u-1", "sessionId": SID, "promptId": "p-1", "origin": {"kind": "human"},
             "message": {"role": "user", "content": "What is a ring?"}},
            {"type": "assistant", "uuid": "a-1", "parentUuid": "u-1", "sessionId": SID,
             "message": {"role": "assistant", "content": _tool_block()}},
            {"type": "assistant", "uuid": "a-2", "parentUuid": "u-1", "sessionId": SID,
             "message": {"role": "assistant", "content": _tool_block()}},
        ],
        "parent_cycle": [
            {"type": "assistant", "uuid": "a-1", "parentUuid": "a-2", "sessionId": SID,
             "message": {"role": "assistant", "content": _tool_block()}},
            {"type": "assistant", "uuid": "a-2", "parentUuid": "a-1", "sessionId": SID,
             "message": {"role": "assistant", "content": "loop"}},
        ],
        "chain_skip_meta_user": [
            {"type": "user", "uuid": "u-old", "sessionId": SID, "promptId": "p-1", "origin": {"kind": "human"},
             "message": {"role": "user", "content": "Earlier human prompt"}},
            {"type": "user", "uuid": "u-meta", "parentUuid": "u-old", "sessionId": SID, "isMeta": True,
             "message": {"role": "user", "content": "Injected meta prompt"}},
            {"type": "assistant", "uuid": "a-1", "parentUuid": "u-meta", "sessionId": SID,
             "message": {"role": "assistant", "content": _tool_block()}},
        ],
        "chain_skip_unknown_attachment": [
            {"type": "user", "uuid": "u-old", "sessionId": SID, "promptId": "p-1", "origin": {"kind": "human"},
             "message": {"role": "user", "content": "Earlier human prompt"}},
            {"type": "attachment", "uuid": "att-bad", "parentUuid": "u-old", "sessionId": SID,
             "attachment": {"type": "user_file_upload"}},
            {"type": "assistant", "uuid": "a-1", "parentUuid": "att-bad", "sessionId": SID,
             "message": {"role": "assistant", "content": _tool_block()}},
        ],
    }
    for name, records in cases.items():
        fp = tmp_path / f"{name}.jsonl"
        _write(fp, records)
        assert locate_tool_use_prompt(fp, "tu-1", session_id=SID, prompt_id="p-1", tool_name=tool) is None, name


def test_s33_preview_matches_persist_across_transcript_store_restart(tmp_path: Path) -> None:
    """S-33: closing and reopening TranscriptStore on the same SQLite DB retains preview file and cwd matches."""
    tmp = tmp_path.resolve()
    docs = tmp / "docs"
    paper = docs / "sub" / "paper.pdf"
    paper.parent.mkdir(parents=True)
    paper.write_bytes(b"%PDF-1.4\n")
    sessions_root = tmp / "claude" / "projects"
    proj = sessions_root / encode_project_dir(str(paper.parent))
    _write(proj / f"{SID}.jsonl", [
        {"type": "user", "uuid": "u-1", "sessionId": SID, "cwd": str(paper.parent),
         "message": {"role": "user", "content": "Inspect paper.pdf"}},
        {"type": "assistant", "uuid": "a-1", "sessionId": SID, "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "tu-1", "name": "Read", "input": {"file_path": str(paper)}},
        ]}},
    ])
    db_path = tmp / "transcripts.sqlite3"
    assets = tmp / "assets"
    assets.mkdir()

    locator1 = SessionLocator(sessions_root, tmp / "claude")
    store1 = TranscriptStore(db_path, assets, locator=locator1)
    try:
        matched1 = store1.match_preview_sessions(paper, workspace_root=docs)
        assert matched1["recommended_sid"] == SID
    finally:
        store1.close()

    # Reopen on the same DB without modifying JSONL (offset == size -> 0 new records scanned).
    locator2 = SessionLocator(sessions_root, tmp / "claude")
    store2 = TranscriptStore(db_path, assets, locator=locator2)
    try:
        assert store2.match(paper) == (SID,)
        matched2 = store2.match_preview_sessions(paper, workspace_root=docs)
        assert matched2["recommended_sid"] == SID
        assert matched2["candidates"][0]["reason"] == "file_evidence"
    finally:
        store2.close()


def test_preview_reloads_an_external_index_without_scanning_caught_up_files(tmp_path, monkeypatch):
    config = _config(tmp_path)
    bundle = TranscriptsBundle.from_workspace_config(config)
    reader = bundle.store
    locator = reader.locator
    path = locator.find_session_file(SID)
    before = Path("/work/proj/notes.tex")
    after = tmp_path / "new" / "notes.tex"
    writer = TranscriptStore(config.state_dir / "transcripts.sqlite3", config.state_dir, locator=locator)
    try:
        def unexpected_scan(*_args, **_kwargs):
            pytest.fail("A current SQLite cursor should not invoke the JSONL scanner")

        writer.refresh(SID)
        monkeypatch.setattr(reader, "_index_session", unexpected_scan)
        assert reader.match_preview_sessions(before)["recommended_sid"] == SID

        draft = path.with_suffix(".tmp")
        _write(draft, [{"cwd": str(after.parent)}])
        draft.replace(path)
        assert writer.refresh(SID)
        assert reader.match_preview_sessions(before)["candidates"] == []
        assert reader.match_preview_sessions(after)["recommended_sid"] == SID
    finally:
        writer.close()
        bundle.close()


def test_preview_deadline_prioritizes_live_and_cwd_and_returns_committed_partial_results(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from uuid import UUID

    from mptranscripts import store as store_module

    root = tmp_path / "projects"
    target = tmp_path / "docs" / "note.txt"
    live, related, unrelated = [str(UUID(int=i)) for i in range(1, 4)]
    for mtime, sid, cwd, n in ((1, live, target.parent, 1), (2, related, target.parent, 10), (3, unrelated, tmp_path, 1)):
        fp = root / "project" / f"{sid}.jsonl"
        _write(fp, [{"cwd": str(cwd), "payload": "x" * 350} for _ in range(n)])
        os.utime(fp, (mtime, mtime))
    roster = tmp_path / "sessions"
    roster.mkdir()
    (roster / f"{os.getpid()}.json").write_text(json.dumps({"sessionId": live, "pid": os.getpid()}))
    store = TranscriptStore(tmp_path / "index.db", tmp_path, locator=SessionLocator(root))
    try:
        scans = []
        now = 0.0
        original = store._index_session

        def scan(sid, *args, **kwargs):
            nonlocal now
            scans.append(sid)
            result = original(sid, *args, **kwargs)
            now += 1
            return result

        monkeypatch.setattr(store_module, "time", SimpleNamespace(monotonic=lambda: now))
        monkeypatch.setattr(store_module, "_REFRESH_BYTES", 512)
        monkeypatch.setattr(store, "_index_session", scan)
        result = store.match_preview_sessions(target, max_seconds=3.0)
        assert result["complete"] is False and result["recommended_sid"] == ""
        assert {row["sid"] for row in result["candidates"]} == {live, related}
        assert scans == [live, related, related]
        assert store.match_preview_sessions(target, max_seconds=0)["complete"] is True
        assert scans[-1] == unrelated and scans.count(live) == 1
    finally:
        store.close()


def test_preview_deadline_can_interrupt_one_oversized_record(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from mptranscripts import store as store_module

    root = tmp_path / "projects"
    target = tmp_path / "docs" / "note.txt"
    fp = root / "project" / f"{SID}.jsonl"
    _write(fp, [{"cwd": str(target.parent), "payload": "x" * 8192}])
    store = TranscriptStore(tmp_path / "index.db", tmp_path, locator=SessionLocator(root))
    try:
        now = 0.0
        reads = 0
        original = os.pread

        def pread(fd, count, offset):
            nonlocal now, reads
            reads += 1
            now += 1
            return original(fd, count, offset)

        monkeypatch.setattr(store_module, "time", SimpleNamespace(monotonic=lambda: now))
        monkeypatch.setattr(store_module, "_REFRESH_BYTES", 512)
        monkeypatch.setattr(store_module, "_OVERSIZED_SCAN_CHUNK", 512)
        monkeypatch.setattr(os, "pread", pread)
        partial = store.match_preview_sessions(target, max_seconds=3)
        assert partial["complete"] is False and partial["candidates"] == []
        assert reads == 3
        assert store.match_preview_sessions(target, max_seconds=-1)["recommended_sid"] == SID
    finally:
        store.close()


@pytest.mark.parametrize("project", ["-cache-explain-cwd", "-Library-Application-Support-Workspace-explain-cwd"])
def test_locator_excludes_legacy_explainer_projects_from_discovery_and_preview(tmp_path, project):
    root = tmp_path / "projects"
    target = tmp_path / "docs" / "note.txt"
    fp = root / project / f"{SID}.jsonl"
    _write(fp, [{"cwd": str(target.parent)}])
    # Model an older process that had already indexed the private project.
    writer = TranscriptStore(tmp_path / "index.db", tmp_path)
    writer.index_session(SID, fp)
    writer.close()
    locator = SessionLocator(root)
    store = TranscriptStore(tmp_path / "index.db", tmp_path, locator=locator)
    try:
        assert locator.iter_session_files(10) == []
        assert locator.find_session_file(SID) is None
        assert locator.find_session_file(SID, include_excluded=True) == fp
        assert store.match_preview_sessions(target)["candidates"] == []
    finally:
        store.close()


def test_s34_and_s35_concurrent_get_turns_during_active_streaming_appends(tmp_path: Path) -> None:
    """S-34 & S-35: concurrent TranscriptView.get_turns() during active JSONL appends never duplicates idx or returns None/404."""
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import time

    from mptranscripts.view import TranscriptView

    tmp = tmp_path.resolve()
    sessions_root = tmp / "claude" / "projects"
    proj = sessions_root / encode_project_dir("/work/stream")
    jsonl = proj / f"{SID}.jsonl"
    _write(jsonl, [
        {"type": "user", "uuid": "u-0", "sessionId": SID, "cwd": "/work/stream",
         "message": {"role": "user", "content": "Initial turn"}},
    ])
    assets = tmp / "assets"
    assets.mkdir()
    view = TranscriptView(SessionLocator(sessions_root, tmp / "claude"), assets)

    stop = threading.Event()
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            for i in range(1, 80):
                line = json.dumps({
                    "type": "assistant" if i % 2 else "user",
                    "uuid": f"t-{i}",
                    "sessionId": SID,
                    "message": {"role": "assistant" if i % 2 else "user", "content": f"Turn number {i}"},
                }) + "\n"
                with jsonl.open("ab") as handle:
                    handle.write(line.encode("utf-8"))
                    handle.flush()
                time.sleep(0.001)
        except BaseException as exc:
            errors.append(exc)
        finally:
            stop.set()

    def reader() -> int:
        reads = 0
        while not stop.is_set() or reads < 5:
            page = view.get_turns(SID, offset=0, limit=200)
            assert page is not None, "active streaming append must never collapse to None/404"
            idxs = [t["idx"] for t in page["turns"]]
            assert idxs == list(range(len(idxs))), f"corrupted/duplicate idx: {idxs[:20]}"
            uuids = [t["uuid"] for t in page["turns"]]
            assert len(uuids) == len(set(uuids)), "duplicate turns observed"
            reads += 1
        return reads

    writer_thread = threading.Thread(target=writer)
    writer_thread.start()
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            counts = [f.result() for f in [pool.submit(reader) for _ in range(4)]]
        assert all(c >= 5 for c in counts)
    finally:
        writer_thread.join(timeout=10)
    assert not errors
    final = view.get_turns(SID, offset=0, limit=200)
    assert final is not None and final["total"] == 80
    assert [t["idx"] for t in final["turns"]] == list(range(80))


def test_s41_transcript_routes_accept_optional_trailing_slash(tmp_path: Path) -> None:
    """S-41: non-wildcard /api/transcript* routes accept an optional trailing slash."""
    config = _config(tmp_path)
    bundle = TranscriptsBundle.from_workspace_config(config)
    bundle.store.refresh(SID)

    async def exercise() -> None:
        socks = bind_sockets(0, address="127.0.0.1")
        port = socks[0].getsockname()[1]
        config.allowed_origins.add(f"http://127.0.0.1:{port}")
        app = create_workspace_app(config, bundles=(bundle,))
        server = HTTPServer(app)
        server.add_sockets(socks)
        http = AsyncHTTPClient(force_instance=True)
        base = f"http://127.0.0.1:{port}"
        headers = {"Sec-Fetch-Site": "same-origin"}
        try:
            for path in (
                f"/api/transcript/turns/?sid={SID}",
                f"/api/transcripts/turns/?session_id={SID}",
                f"/api/transcripts/search/?session_id={SID}&q=Heine",
            ):
                resp = await http.fetch(base + path, headers=headers, raise_error=False)
                assert resp.code == 200, (path, resp.code)
        finally:
            server.stop()
            await asyncio.wait_for(server.close_all_connections(), 5)
            http.close()
            close_workspace_app(app)

    try:
        asyncio.run(exercise())
    finally:
        bundle.close()
