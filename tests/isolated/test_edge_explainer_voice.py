"""Wave 10 suite 11: exercise the Explainer and Voice in isolated real Edge.

Workspace owns the HTTP routes, watch streams, state, and renderers. Only model
and compiler peers, legacy wire fixtures, and the mobile keyboard are simulated.
"""
from __future__ import annotations

from collections import Counter
import json
import re
import sys
from threading import Event
from urllib.parse import parse_qs, urljoin, urlsplit

import pytest

from _edge_harness import expect_terminal_connected


_WS_EXPLAIN = re.compile(r"/ws/explain(?:\?|$)")
_EXPLAIN_ROOT = '[data-role="explainer-root"]'
_DRAFT = '[data-role="explainer-draft"]'
_SEND = '[data-action="explainer-start"]'
_DELETE = "/api/explain/event/delete"
_QUESTION = "What is the spectral radius?"


def _open_explainer(page):
    from playwright.sync_api import expect

    pane = page.locator("#explainer-panel")
    if parse_qs(urlsplit(page.url).query).get("win") != ["explain"] and not pane.is_visible():
        selector = '#tabs [data-pane="explain"]' if page.locator("#tabs").is_visible() else "#toggle-explainer"
        page.locator(selector).click()
    expect(pane.locator(_DRAFT)).to_be_visible()
    return pane


def _post(page, path, action):
    with page.expect_response(lambda res: urlsplit(res.url).path == path and res.request.method == "POST") as pending:
        action()
    response = pending.value
    assert response.ok, (path, response.status, response.text())
    return response.json(), response.request.post_data_json


def _session(page):
    response = page.request.get(urljoin(page.url, "/api/explain/session"))
    assert response.ok, response.text()
    return response.json()["events"]


def _wait_socket(page, path, state=1):
    page.wait_for_function(
        "([path, state]) => window.__edgeSockets.some(s => new URL(s.url).pathname === path && s.readyState === state)",
        arg=[path, state], timeout=6000,
    )


_OBSERVE_CLAIMS = """(() => {
    if (window.top !== window) return;
    const seen = window.detachedMessages = [];
    const samples = window.detachedSamples = [];
    const bus = new BroadcastChannel('ws:detached-panels');
    bus.addEventListener('message', ({data}) => {
        if (data?.kind === 'explain') seen.push({...data, observedAt: performance.now()});
    });
    const started = performance.now();
    const timer = setInterval(() => {
        if (document.body) {
            const pane = document.querySelector('#explainer-panel');
            samples.push({at: performance.now(), off: document.body.classList.contains('ex-off'),
                visible: Boolean(pane?.getClientRects().length)});
        }
        if (performance.now() >= started + 3500) clearInterval(timer);
    }, 50);
})();"""


def test_explainer_collapse_popup_broadcast_claim_and_pake_retirement(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(enable=("explainer",)) as ws:
        parent = ws.open_page(path=None)
        parent.context.add_init_script(_OBSERVE_CLAIMS)
        parent.goto(ws.url)
        expect_terminal_connected(parent)
        pane = _open_explainer(parent)
        toggle = parent.locator("#toggle-explainer")
        toggle.click()
        expect(pane).to_be_hidden()
        expect(parent.locator("body")).to_have_class(re.compile(r"\bex-off\b"))
        assert parent.evaluate("localStorage.exoff") == "1"
        parent.reload()
        expect(toggle).to_be_visible()
        expect(pane).to_be_hidden()
        _open_explainer(parent)
        assert parent.evaluate("localStorage.exoff") == "0"

        def expect_claimed(page):
            expect(page.locator("body")).to_have_class(re.compile(r"\bex-off\b"))
            expect(page.locator("#explainer-panel")).to_be_hidden()
            expect(page.locator("#exback")).to_be_visible()
            expect(page.locator("#toggle-explainer")).to_be_hidden()
            assert page.evaluate("localStorage.exoff") == "0"

        with parent.expect_popup() as opened:
            parent.locator("#expop").click()
        child = opened.value
        expect(child.locator("body")).to_have_class(re.compile(r"\bwin-explain\b"))
        assert parse_qs(urlsplit(child.url).query)["win"] == ["explain"]
        expect(child.locator("#explainer-panel")).to_be_visible()
        expect(child.locator("#exdock")).to_be_visible()
        _wait_socket(child, "/ws/explain")
        child.wait_for_function("""() => __edgeFrames.some(f => f.direction === 'received' &&
            new URL(f.url).pathname === '/ws/explain' && JSON.parse(f.data).reason === 'watch_sync')""", timeout=6000)
        assert not child.evaluate("__edgeSockets.some(s => ['/ws', '/ws/sys'].includes(new URL(s.url).pathname))")
        expect(child.locator(".ws-terminal-viewport .xterm")).to_have_count(0)
        expect_claimed(parent)
        parent.wait_for_function("detachedMessages.some(m => ['claim', 'here'].includes(m.type))", timeout=6000)
        expect_terminal_connected(parent)

        parent.reload()
        expect_claimed(parent)
        parent.wait_for_function(
            "performance.now() >= 2200 && detachedSamples.length >= 30 && detachedMessages.some(m => m.type === 'here')",
            timeout=6000,
        )
        observation = parent.evaluate("""() => {
            const here = detachedMessages.find(m => m.type === 'here').observedAt;
            const firstOff = detachedSamples.find(s => s.off)?.at ?? here;
            return {here, firstOff, count: detachedSamples.length,
                samples: detachedSamples.filter(s => s.at >= Math.min(here, firstOff))};
        }""")
        samples = observation["samples"]
        assert observation["count"] >= 30 and samples, observation
        rebound = [s for s in samples if not s["off"] or s["visible"]]
        # Finish pull/dock coverage even when the reload flashed open.
        flash = (observation["here"], observation["firstOff"], rebound)

        # A tab with no opener has to discover the existing claim, not inherit it.
        peer = ws.open_page()
        assert peer.evaluate("window.opener === null")
        expect_claimed(peer)
        peer.wait_for_function("detachedMessages.some(m => m.type === 'here')", timeout=6000)
        # Pake cannot close a window via this JS API. Exercise the real retired stub and resume.
        child.evaluate("window.close = () => {}")
        peer.locator("#exback").click()
        retired = child.locator("#window-retired")
        expect(retired).to_be_visible()
        expect(child.locator("#explainer-panel")).to_be_hidden()
        _wait_socket(child, "/ws/explain", 3)
        assert child.evaluate("__edgeSockets.filter(s => new URL(s.url).pathname === '/ws/explain')"
                              ".every(s => s.readyState === WebSocket.CLOSED)")
        for page in (parent, peer):
            expect(page.locator("#explainer-panel")).to_be_visible()
            expect(page.locator("#exback")).to_be_hidden()
            assert page.evaluate("localStorage.exoff") == "0"
        child.locator("#window-continue").click()
        expect(retired).to_be_hidden()
        _wait_socket(child, "/ws/explain")
        expect_claimed(parent)
        child.locator("#exdock").click()
        expect(retired).to_be_visible()
        expect(pane).to_be_visible()
        expect(parent.locator("#exback")).to_be_hidden()
        assert parent.evaluate("localStorage.exoff") == "0"
        parent.wait_for_function("detachedMessages.filter(m => m.type === 'gone').length === 2", timeout=6000)
        # The independent desktop tab becomes the active terminal owner. The
        # detached child itself must never have opened either terminal socket.
        expect_terminal_connected(peer)
        assert not child.evaluate("__edgeSockets.some(s => ['/ws', '/ws/sys'].includes(new URL(s.url).pathname))")
        assert not rebound, f"Parent pane flashed on reload (first here, first collapsed, reopen samples): {flash}"


# A local peer for the native CLI protocol. Keep the real runtime, jobs, storage,
# and /ws/explain; the fixture HTTP server controls when a result can finish.
_NATIVE_PEER = r'''
import json
import sys
from urllib.request import Request, urlopen


def emit(frame):
    print(json.dumps(frame), flush=True)


sid = next(sys.argv[sys.argv.index(flag) + 1] for flag in ("--session-id", "--resume") if flag in sys.argv)
for raw in sys.stdin:
    frame = json.loads(raw)
    if frame["type"] == "control_request":
        emit({"type": "control_response", "response": {
            "subtype": "success", "request_id": frame["request_id"], "response": {"ok": True},
        }})
    if frame["type"] != "user":
        continue
    request = Request(UPSTREAM + "/native", data=json.dumps({
        "prompt": frame["message"]["content"], "sid": sid,
    }).encode(), headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=15) as response:
        ready = json.loads(response.readline())
        if ready.get("partial"):
            emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 0,
                                                   "content_block": {"type": "text", "text": ""}}})
            emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                                                   "delta": {"type": "text_delta", "text": ready["partial"]}}})
        final = json.loads(response.readline())
    if not final["error"] and ready.get("partial"):
        emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                                               "delta": {"type": "text_delta", "text": "\n\n" + final["result"]}}})
        emit({"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}})
    emit({"type": "result", "subtype": "error_during_execution" if final["error"] else "success",
          "is_error": final["error"], "result": final["result"], "session_id": sid,
          "usage": {"input_tokens": 123456, "output_tokens": 12}})
'''


class _NativeUpstream:
    def __init__(self):
        self.release = Event()
        self.requests = []
        self.counts = Counter()

    def __call__(self, handler):
        if handler.path != "/native" or handler.command != "POST":
            handler.send_error(404)
            return
        data = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
        question = data["prompt"].rsplit("Question: ", 1)[1]
        self.requests.append(data)
        self.counts[question] += 1
        first = question == _QUESTION and self.counts[question] == 1
        failed = question == "This request will fail"
        result = ("Fixture generation failed" if failed else
                  f"Spectral radius answer version {self.counts[question]}" if question == _QUESTION else
                  f"Answered: {question}")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/x-ndjson")
        handler.end_headers()
        handler.wfile.write(json.dumps({"partial": "Streaming the first version" if first else ""}).encode() + b"\n")
        handler.wfile.flush()
        if first and not self.release.wait(12):
            result, failed = "Browser did not acknowledge the live delta", True
        handler.wfile.write(json.dumps({"result": result, "error": failed}).encode() + b"\n")


def _settings(ws, configure):
    # Extend only this harness's generated settings; its isolation and teardown stay intact.
    upstream_args = ws._upstream_args

    def args(upstream):
        argv = upstream_args(upstream)
        path = ws.root / "bundle-settings.json"
        settings = json.loads(path.read_text())
        configure(ws, settings, upstream)
        path.write_text(json.dumps(settings), encoding="utf-8")
        return argv

    ws._upstream_args = args
    return ws


def _native_settings(ws, settings, upstream):
    peer = ws.root / "native-peer"
    peer.write_text(f"#!{sys.executable}\nUPSTREAM = {upstream!r}\n" + _NATIVE_PEER, encoding="utf-8")
    peer.chmod(0o700)
    settings["explainer"]["claude_bin"] = str(peer)


def _ask(page, question):
    page.locator(_DRAFT).fill(question)
    body, sent = _post(page, "/api/explain/ask", page.locator(_SEND).click)
    assert (sent["question"], body["ok"]) == (question, True), body
    return body["turn_id"]


def _answer(page, turn_id):
    return page.locator(f'[data-ev-id="{turn_id}:assistant"].cc-a')


def test_real_ask_live_delta_retry_version_and_native_context(edge_workspace):
    from playwright.sync_api import expect

    model = _NativeUpstream()
    with _settings(edge_workspace(enable=("explainer",), stub=model), _native_settings) as ws:
        page = ws.open_page()
        _open_explainer(page)
        _wait_socket(page, "/ws/explain")
        try:
            tid = _ask(page, _QUESTION)
            live = page.locator(f'.cc-live-turn[data-live-turn-id="{tid}"]')
            expect(live).to_contain_text("Streaming the first version")
            expect(live).to_be_visible()
            expect(page.locator('[data-action="explainer-stop"]')).to_be_visible()
            assert not model.release.is_set()
            assert any(frame["direction"] == "received" and urlsplit(frame["url"]).path == "/ws/explain"
                       and json.loads(frame["data"]).get("type") == "explain_live_delta"
                       and json.loads(frame["data"]).get("turn_id") == tid for frame in ws.frames(page))
        finally:
            model.release.set()
        answer = _answer(page, tid)
        current = answer.locator(".ex-attempt-nav")
        expect(answer).to_contain_text("Spectral radius answer version 1")
        expect(live).to_be_hidden()
        result, sent = _post(page, "/api/explain/turn/retry", answer.locator('[data-action="retry-turn"]').click)
        assert sent["turn_id"] == tid and sent["mode"] == "same_params" and result["ok"]
        expect(answer).to_contain_text("Spectral radius answer version 2")
        expect(current).to_contain_text("2 / 2")
        for action, version in (("attempt-prev", 1), ("attempt-next", 2)):
            switched, sent = _post(page, "/api/explain/turn/attempt", answer.locator(f'[data-action="{action}"]').click)
            assert switched["switched"] and sent["version"] == version and sent["turn_id"] == tid
            expect(answer).to_contain_text(f"Spectral radius answer version {version}")
            expect(current).to_contain_text(f"{version} / 2")

        result, sent = _post(page, "/api/explain/event/context", answer.locator('[data-action="context-exclude"]').click)
        assert sent["excluded"] is True and result["context_turn_id"] == tid and result["changed"]
        folded = page.locator(f'.cc-excluded-turn[data-context-turn-id="{tid}"]')
        expect(folded.locator("summary")).to_contain_text("已排除的问答")
        expect(answer).to_have_count(0)
        folded.locator("summary").click()
        expect(folded.locator(".cc-excluded-content")).to_contain_text(_QUESTION)
        expect(folded.locator(".cc-excluded-content")).to_contain_text("Spectral radius answer version 2")
        hidden_tid = _ask(page, "After excluding")
        expect(_answer(page, hidden_tid)).to_contain_text("Answered: After excluding")
        assert _QUESTION not in model.requests[-1]["prompt"]
        assert f"[Prior turn {tid}]" not in model.requests[-1]["prompt"]

        result, sent = _post(page, "/api/explain/event/context", folded.locator('[data-action="context-restore"]').click)
        assert sent["excluded"] is False and result["context_turn_id"] == tid and result["changed"]
        expect(folded).to_have_count(0)
        expect(answer).to_contain_text("Spectral radius answer version 2")
        restored_tid = _ask(page, "After restoring")
        expect(_answer(page, restored_tid)).to_contain_text("Answered: After restoring")
        assert _QUESTION in model.requests[-1]["prompt"]
        assert f"[Prior turn {tid}]" in model.requests[-1]["prompt"]
        assert len({msg["sid"] for msg in model.requests}) == 4


def test_failed_turn_delete_requires_inline_confirmation_and_preserves_other_turns(edge_workspace):
    from playwright.sync_api import expect

    model = _NativeUpstream()
    with _settings(edge_workspace(enable=("explainer",), stub=model), _native_settings) as ws:
        page = ws.open_page()
        dialogs = []
        deletes = []

        def on_dialog(dialog):
            dialogs.append(dialog.type)
            dialog.accept()

        page.on("dialog", on_dialog)
        page.on("request", lambda req: deletes.append(req.post_data_json)
                if req.method == "POST" and urlsplit(req.url).path == _DELETE else None)
        pane = _open_explainer(page)
        good = _ask(page, "This request will succeed")
        expect(_answer(page, good)).to_contain_text("Answered: This request will succeed")
        bad = _ask(page, "This request will fail")
        failed = pane.locator(f'.cc-failed[data-failed-turn-id="{bad}"]')
        delete = failed.locator('[data-action="delete-failed"]')
        expect(delete).to_be_enabled()
        failed.locator("summary").click()
        expect(failed).to_contain_text("Fixture generation failed")
        delete.click()
        bar = pane.locator(f"{_EXPLAIN_ROOT} > .ex-confirm")
        expect(bar).to_be_visible()
        expect(bar.locator(".ex-confirm-msg")).to_contain_text("确定删除这次失败的请求")
        expect(bar.locator(".ex-confirm-yes")).to_have_text("删除")
        rect = bar.bounding_box()
        assert rect and 0 <= rect["y"] < rect["y"] + rect["height"] <= page.viewport_size["height"]
        assert not dialogs and not deletes
        assert {good, bad} <= {ev["turn_id"] for ev in _session(page)}
        bar.locator(".ex-confirm-no").click()
        expect(bar).to_have_count(0)
        expect(delete).to_be_enabled()
        assert {good, bad} <= {ev["turn_id"] for ev in _session(page)}
        assert not deletes
        delete.click()
        removed, _ = _post(page, _DELETE, bar.locator(".ex-confirm-yes").click)
        assert removed["deleted"] and removed["turn_id"] == bad
        expect(bar).to_have_count(0)
        expect(failed).to_have_count(0)
        expect(_answer(page, good)).to_contain_text("Answered: This request will succeed")
        assert {ev["turn_id"] for ev in _session(page)} == {good}
        assert len(deletes) == 1 and not dialogs
        page.reload()
        expect(_answer(page, good)).to_be_visible()
        expect(failed).to_have_count(0)


def _seed_records(ws, *, records=(), notes=()):
    (ws.state / "explainer-state.json").write_text(json.dumps({
        "sessions": {"main": list(records)}, "note_drafts": {note["event_id"]: note for note in notes},
    }), encoding="utf-8")


def _record(turn, question, answer):
    return {"turn_id": turn, "event_id": turn, "question": question, "answer": answer, "status": "completed"}


def _note(event, title):
    return {"event_id": event, "eid": "main", "active_version": 1, "versions": [
        {"version": 1, "rel_path": f"Notes/{title}.md", "title": title, "content": f"# {title}"},
    ]}


def test_note_dismiss_keeps_draft_folded_and_approve_writes_vault(edge_workspace):
    from playwright.sync_api import expect

    approve, dismiss = _note("approve", "Approved model"), _note("dismiss", "Deferred model")
    with _settings(edge_workspace(enable=("explainer", "knowledge")),
                   lambda ws, cfg, _: _seed_records(ws, notes=[approve, dismiss])) as ws:
        page = ws.open_page()
        _open_explainer(page)
        deferred = page.locator('[data-ev-id="dismiss"]')
        approved = page.locator('[data-ev-id="approve"]')
        note_file = ws.state / "knowledge-vault" / "Vault" / "Notes" / "Approved model.md"
        assert not note_file.exists()
        result, sent = _post(page, "/api/explain/note/dismiss", deferred.locator('[data-action="note-dismiss"]').click)
        assert sent["event_id"] == "dismiss" and result["draft"]["dismissed"] is True
        expect(deferred.locator("summary")).to_contain_text("Deferred model")
        expect(deferred.locator(".ex-note-inline")).to_have_count(0)
        deferred.locator("summary").click()
        expect(deferred.locator('[data-role="note-content"]')).to_have_value("# Deferred model")
        assert not note_file.with_name("Deferred model.md").exists()

        # Older drafts are auto-folded while a later event exists.
        approved.locator("summary").click()
        edited = "# Approved model\n\nWritten only after the owner's approval.\n"
        approved.locator('[data-role="note-content"]').fill(edited)
        result, sent = _post(page, "/api/explain/note/approve", approved.locator('[data-action="note-approve"]').click)
        assert sent["event_id"] == "approve" and sent["content"] == edited
        assert result["ok"] and result["note"]["rel_path"] == "Notes/Approved model.md"
        expect(page.locator(".ob-page")).to_contain_text("Written only after the owner's approval.")
        assert note_file.read_text() == edited
        assert not note_file.with_name("Deferred model.md").exists()


def _capture_watch(page):
    sockets = []

    def capture(socket):
        # Connect to the real watch but control which fixture frames reach the app.
        # A spontaneous server resync would overwrite the injected legacy events.
        socket.connect_to_server().on_message(lambda _message: None)
        sockets.append(socket)

    page.route_web_socket(_WS_EXPLAIN, capture)
    return sockets


def _send_explain(socket, kind, **data):
    socket.send(json.dumps({"type": kind, "eid": "main", **data}))


def test_legacy_flat_and_proposal_remediation_is_inert_and_held_keeps_question(edge_workspace):
    from playwright.sync_api import expect

    flat = {
        "id": "flat", "role": "assistant", "text": "Flat payload prose",
        "verdict": "source_error_suspected", "verdict_reason": "RETIRED_FLAT_REASON",
        "remediation_draft": "RETIRED_FLAT_COMMAND", "remediation_active_v": 1,
        "remediation_versions": [{"v": 1, "command": "RETIRED_FLAT_COMMAND"}, {"v": 2, "command": "RETIRED_REVISION"}],
        "inquiry": {"status": "draft", "draft": "RETIRED_INQUIRY"},
        "preview_review": {"rel_path": "paper.md", "remediation": {"draft": "RETIRED_PREVIEW", "status": "draft"}},
    }
    proposals = {
        "id": "proposals", "role": "assistant", "text": "Proposal payload prose",
        "proposals": [
            {"kind": "remediation_draft", "proposal_id": "pending", "status": "pending",
             "payload": {"summary": "RETIRED_SUMMARY", "command": "RETIRED_PENDING"}},
            {"kind": "remediation_draft", "proposal_id": "skipped", "skipped": True,
             "payload": {"summary": "RETIRED_SKIPPED", "command": "RETIRED_SKIPPED_COMMAND"}},
        ],
    }
    with _settings(edge_workspace(enable=("explainer",)), lambda ws, cfg, _: _seed_records(ws, records=[
        _record("baseline", "Baseline question", "Baseline answer"),
    ], notes=[_note("kept-note", "Preserved note")])) as ws:
        page = ws.open_page(path=None)
        sockets = _capture_watch(page)
        legacy_posts = []
        page.on("request", lambda req: legacy_posts.append(req.url) if req.method == "POST"
                and re.search(r"^/api/explain/(?:remediat|inquiry)", urlsplit(req.url).path) else None)
        page.goto(ws.url)
        _open_explainer(page)
        expect(_answer(page, "baseline")).to_contain_text("Baseline answer")
        _wait_socket(page, "/ws/explain")
        for ev in (flat, proposals, {"id": "held-user", "role": "user", "text": "Held original question"},
                   {"id": "held", "role": "assistant", "held": True, "verdict_reason": "RETIRED_HELD_REASON",
                    "context_excludable": True},
                   {"id": "held-excluded-user", "role": "user", "text": "Excluded original question",
                    "context_excluded": True, "context_turn_id": "excluded"},
                   {"id": "held-excluded", "role": "assistant", "held": True, "context_excluded": True,
                    "context_excludable": True, "context_turn_id": "excluded", "verdict_reason": "RETIRED_EXCLUDED_REASON"}):
            _send_explain(sockets[0], "explain_update", new_event=ev)
        flat_turn = page.locator('[data-ev-id="flat"]')
        proposal_turn = page.locator('[data-ev-id="proposals"]')
        expect(flat_turn).to_contain_text("Flat payload prose")
        expect(proposal_turn).to_contain_text("Proposal payload prose")
        held = page.locator('.cc-held[data-ev-id="held"]')
        excluded = page.locator('.cc-excluded-turn[data-context-turn-id="excluded"]')
        expect(held.locator("summary")).to_contain_text("已弃用：Held original question")
        held.locator("summary").click()
        excluded.locator("summary").click()
        expect(held.locator(".cc-ptext")).to_have_text("Held original question")
        expect(excluded.locator(".cc-excluded-content")).to_contain_text("Excluded original question")
        expect(held.locator('[data-action="context-exclude"]')).to_be_visible()
        expect(excluded.locator('[data-action="context-restore"]')).to_be_visible()
        for turn in (flat_turn, held, excluded):
            expect(turn.locator('.ex-rem, .ex-ver-bar, textarea, [data-action^="remediation-"]')).to_have_count(0)
            expect(turn.get_by_role("button", name=re.compile(r"让它去修|确认发送质询|发送.*整改|^v\d"))).to_have_count(0)
            expect(turn).not_to_contain_text(re.compile(r"RETIRED_|整改草案|核查理由"))
        # S-26: Native MCP ev.proposals (kind='remediation_draft') render editable pending + folded skipped cards.
        pending_card = proposal_turn.locator('[data-proposal-id="pending"]')
        skipped_card = proposal_turn.locator('[data-proposal-id="skipped"]')
        expect(pending_card).to_contain_text("整改草案 · 待你确认发送")
        expect(pending_card.locator("textarea")).to_have_value("RETIRED_PENDING")
        expect(skipped_card.locator(".cc-fold-body")).to_be_hidden()
        skipped_card.locator('[data-action="remediation-toggle"]').click()
        expect(skipped_card.locator(".cc-fold-body")).to_be_visible()
        note = page.locator('[data-ev-id="kept-note"]')
        expect(note.locator("summary")).to_contain_text("Preserved note")
        note.locator("summary").click()
        expect(note.locator('[data-role="note-content"]')).to_have_value("# Preserved note")
        assert legacy_posts == []


def test_live_context_warning_and_meter_use_real_count_not_configured_limit(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(enable=("explainer",)) as ws:
        page = ws.open_page(path=None)
        sockets = _capture_watch(page)
        page.goto(ws.url)
        pane = _open_explainer(page)
        _wait_socket(page, "/ws/explain")
        page.wait_for_function("""() => __edgeFrames.some(f => f.direction === 'received' &&
            new URL(f.url).pathname === '/ws/explain' && JSON.parse(f.data).reason === 'watch_sync')""", timeout=6000)
        expect(pane.locator(".ex-ctx-meter")).to_have_text("上下文 —")
        socket = sockets[0]
        _send_explain(socket, "explain_runtime_status", status={
            "running": True, "busy": False, "context_tokens": 123456, "context_limit": 850000,
        })
        expect(pane.locator(".ex-status-dock")).to_contain_text("上下文 123K")
        expect(pane.locator(".ex-ctx-meter")).to_have_text("上下文 123K")
        expect(pane.locator(".ex-status-dock")).not_to_contain_text(re.compile(r"850K|123K\s*/"))
        banner = pane.locator('.ex-ctx-warn[role="alert"]')
        _send_explain(socket, "explain_context_warning", turn_id="old", message="Previous native context is missing")
        expect(banner).to_be_visible()
        expect(banner).to_contain_text("Previous native context is missing")
        banner.get_by_role("button").click()
        expect(banner).to_be_hidden()
        _send_explain(socket, "explain_context_warning", turn_id="next", message="New context warning")
        expect(banner).to_contain_text("New context warning")
        _send_explain(socket, "explain_stream_refresh", turn_id="next", reason="turn_started")
        expect(banner).to_be_hidden()


def test_http_ask_warning_is_rendered_and_clears_on_next_turn(edge_workspace):
    from playwright.sync_api import expect

    # The native bundle currently returns no warning for asks. Supply the legacy
    # response field on a successful real ask without bypassing its state/job path.
    model = _NativeUpstream()
    with _settings(edge_workspace(enable=("explainer",), stub=model), _native_settings) as ws:
        page = ws.open_page(path=None)
        sockets = _capture_watch(page)

        def add_warning(route):
            backend = route.fetch()
            assert backend.ok, backend.text()
            body = backend.json()
            assert body["ok"]
            route.fulfill(response=backend, json={**body, "context_warning": "HTTP context gap"})

        page.route("**/api/explain/ask", add_warning, times=1)
        page.goto(ws.url)
        pane = _open_explainer(page)
        _wait_socket(page, "/ws/explain")
        tid = _ask(page, "Start with missing context")
        assert any(ev["id"] == f"{tid}:user" for ev in _session(page))
        banner = pane.locator('.ex-ctx-warn[role="alert"]')
        expect(banner).to_contain_text("HTTP context gap")
        expect(banner).to_be_visible()
        _send_explain(sockets[0], "explain_stream_refresh", reason="turn_started", turn_id="following-turn")
        expect(banner).to_be_hidden()


_LEAN_PEER = r'''
import re
import sys

if sys.argv[1:] == ["--version"]:
    print("Lean (fixture compiler)")
else:
    assert sys.argv[1:] == ["--stdin"]
    source = sys.stdin.read()
    assert "#check Nat" in source
    match = re.search(r"AXCHK[0-9a-f]+", source)
    if match:
        print(f"{match[0]}\tDONE\t0")
'''


def test_lean_check_without_declaration_is_not_a_pass(edge_workspace):
    from playwright.sync_api import expect

    def settings(ws, cfg, _):
        _seed_records(ws, records=[_record("lean", "Check a Lean snippet", "```lean4\n#check Nat\n```")])
        peer = ws.root / "lean-peer"
        peer.write_text(f"#!{sys.executable}\n" + _LEAN_PEER, encoding="utf-8")
        peer.chmod(0o700)
        cfg["explainer"]["lean"] = {"executable": str(peer)}

    with _settings(edge_workspace(enable=("explainer",)), settings) as ws:
        page = ws.open_page()
        _open_explainer(page)
        answer = _answer(page, "lean")
        result, sent = _post(page, "/api/lean/verify", answer.locator('[data-action="lean-verify"]').click)
        assert sent["code"] == "#check Nat"
        assert result["status"] == "unchecked" and result["verified"] is False
        detail = answer.locator("details.cc-sub-d.warn")
        expect(detail.locator("summary")).to_contain_text(re.compile("未核实.*不算通过"))
        expect(answer.locator("details.cc-sub-d.ok")).to_have_count(0)
        detail.locator("summary").click()
        expect(detail.locator(".cc-dimline")).to_contain_text("no traceable declaration")


def _seed_knowledge(ws, settings, upstream):
    settings["knowledge"] = {"graphiti_url": upstream + "/mcp"}
    vault = ws.state / "knowledge-vault"
    note = vault / "Vault" / "Math" / "Basis.md"
    note.parent.mkdir(parents=True)
    note.write_text("---\ntitle: Basis\ncategory: Math\n---\n\n# Basis\n\nOrthogonal basis note.\n", encoding="utf-8")
    profile = vault / ".kb-sync" / "profile" / "learner-profile.yaml"
    profile.parent.mkdir(parents=True)
    profile.write_text("mental_models:\n  Basis:\n    summary: Linearly independent spanning set\n    domain: Math\n", encoding="utf-8")


class _GraphitiUpstream:
    fixtures = {
        "search_memory_facts": ("facts", {"fact": "Hilbert space is complete", "uuid": "fact-1"}),
        "search_nodes": ("nodes", {"name": "HilbertSpaceEntity", "uuid": "node-1"}),
    }

    def __init__(self):
        self.calls = []

    def __call__(self, handler):
        if handler.command != "POST" or handler.path != "/mcp":
            handler.send_error(404)
            return
        request = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
        method = request["method"]
        if method == "notifications/initialized":
            handler.send_response(202)
            handler.end_headers()
            return
        if method == "initialize":
            result = {"protocolVersion": request["params"]["protocolVersion"], "capabilities": {},
                      "serverInfo": {"name": "graphiti-fixture", "version": "1.0"}}
        elif method == "tools/list":
            result = {"tools": [{"name": tool, "inputSchema": {"type": "object"}} for tool in self.fixtures]}
        elif method == "tools/call":
            params = request["params"]
            tool, args = params["name"], params["arguments"]
            query = args["query"]
            self.calls.append((tool, query))
            key, row = self.fixtures[tool]
            payload = {key: [row] if query == "hilbert" else []}
            if query == "graphfail":
                payload = {"error": "Fixture rejected the query"}
            result = {"content": [{"type": "text", "text": json.dumps(payload)}]}
        else:
            handler.send_error(400)
            return
        wire = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(wire)))
        handler.end_headers()
        handler.wfile.write(wire)


def _kb_sidebar(page):
    sidebar = page.locator('.ob-side')
    if not sidebar.is_visible():
        page.locator('[data-action="kb-toggle-side"]').click()
    return sidebar


def test_knowledge_graphiti_queries_report_match_empty_and_error(edge_workspace):
    from playwright.sync_api import expect

    stub = _GraphitiUpstream()
    with _settings(edge_workspace(enable=("explainer", "knowledge"), stub=stub), _seed_knowledge) as ws:
        page = ws.open_page((1440, 900), path="/?win=explain")
        _open_explainer(page).locator('[data-action="explainer-tab-kb"]').click()
        sidebar = _kb_sidebar(page)
        expect(sidebar.locator('[data-rel="Math/Basis.md"]')).to_be_visible()
        with page.expect_response(re.compile(r"/api/kb/manual/memory$")) as response:
            sidebar.locator('[data-action="kb-profile"]').click()
        assert response.value.ok and response.value.json()["graphiti_queried"] is False
        profile = page.locator(".ob-page")
        expect(profile).to_contain_text("Linearly independent spanning set")
        expect(profile.locator("h2").filter(has_text="Graphiti")).to_have_count(0)
        assert stub.calls == []

        def query(term):
            search = sidebar.locator('[data-role="kb-search"]')
            search.fill(term)
            search.press("Enter")

        query("hilbert")
        expect(profile).to_contain_text("Hilbert space is complete")
        assert ("search_memory_facts", "hilbert") in stub.calls
        query("no-match")
        expect(profile).to_contain_text("Graphiti 对「no-match」没有匹配的事实")
        expect(profile).not_to_contain_text("查询失败")
        query("graphfail")
        expect(profile).to_contain_text("Graphiti 查询失败：remote_error")
        expect(profile).not_to_contain_text("没有匹配")
        query("")
        expect(profile.locator("h2").filter(has_text="Graphiti")).to_have_count(0)
        no_search_calls = len(stub.calls)
        with page.expect_response(re.compile(r"/api/kb/graph$")) as response:
            page.locator('[data-action="kb-graph"]').click()
        assert response.value.ok and response.value.json()["graphiti_queried"] is False
        graph_note = page.locator(".ob-graph-note")
        expect(graph_note).to_contain_text("未查询")
        expect(page.locator(".ob-gnode")).not_to_have_count(0)
        expect(page.locator(".ob-glabel").filter(has_text="HilbertSpaceEntity")).to_have_count(0)
        assert len(stub.calls) == no_search_calls
        query("hilbert")
        expect(page.locator(".ob-glabel").filter(has_text="HilbertSpaceEntity")).to_have_count(1)
        assert ("search_nodes", "hilbert") in stub.calls
        query("graphfail")
        expect(graph_note).to_contain_text("Graphiti 查询失败：remote_error")
        expect(graph_note).not_to_contain_text("成功")


def test_unreadable_learning_profile_does_not_hide_vault_or_offer_fake_empty_form(edge_workspace):
    from playwright.sync_api import expect

    with _settings(edge_workspace(enable=("explainer", "knowledge")), _seed_knowledge) as ws:
        page = ws.open_page((1440, 900), path="/?win=explain")
        pane = _open_explainer(page)
        kb = pane.locator('[data-action="explainer-tab-kb"]')
        kb.click()
        sidebar = _kb_sidebar(page)
        basis = sidebar.locator('[data-rel="Math/Basis.md"]')
        basis.click()
        profile = page.locator(".ob-page")
        expect(profile).to_contain_text("Orthogonal basis note.")
        banner = page.locator('.ob-banner-slot .ob-profile-err[role="alert"]')
        expect(banner).to_be_hidden()
        pane.locator('[data-action="explainer-tab-chat"]').click()
        broken = ws.state / "knowledge-vault" / ".kb-sync" / "profile" / "learner-profile.yaml"
        broken.write_text(":::broken: [unclosed yaml\n", encoding="utf-8")

        def reflect_legacy_profile_error(route):
            # The manual profile endpoint deliberately uses 503 for bad YAML.
            # Keep the browser's zero-5xx gate: drive its legacy 200 error-field
            # path from the real notes endpoint, not a fabricated success profile.
            notes = page.request.get(urljoin(page.url, "/api/kb/notes"))
            assert notes.ok and notes.json()["profile"] is None
            route.fulfill(json={"profile_error": notes.json()["profile_error"]})

        page.route("**/api/kb/manual/memory", reflect_legacy_profile_error)
        kb.click()
        expect(banner).to_be_visible()
        expect(banner).to_contain_text("学习画像读取失败")
        expect(basis).to_be_visible()
        expect(profile).to_contain_text("Orthogonal basis note.")
        sidebar.locator('[data-action="kb-profile"]').click()
        expect(profile.locator('.ob-profile-err[role="alert"]')).to_contain_text("未以空档案替代")
        expect(profile).not_to_contain_text("当前心智模型与理解脉络")
        expect(profile.locator(".ob-addpref")).to_have_count(0)
        expect(banner).to_be_hidden()
        # Legacy acceptance also requires that the banner name the broken file.
        expect(profile.locator('.ob-profile-err[role="alert"]')).to_contain_text("learner-profile.yaml")


_WIDE_TEX = " + ".join(r"\frac{\alpha_i + \beta_i}{\gamma_i}" for _ in range(28))
_WIDE_ANSWER = ("Unbroken: " + "W" * 400 + "\n\n"
                + "| " + " | ".join(f"Long header {i}" for i in range(12)) + " |\n"
                + "| " + " | ".join(["---"] * 12) + " |\n"
                + "| " + " | ".join(["Nonwrapping cell value"] * 12) + " |\n\n"
                + f"$$\n{_WIDE_TEX}\n$$\n\nInline formula: "
                + r"\(\underbrace{" + _WIDE_TEX + r"}_{\mathrm{one\ atom}}\).")


def test_explainer_390px_scroll_containment_touch_and_localized_settings(edge_workspace):
    from playwright.sync_api import expect

    with _settings(edge_workspace(enable=("explainer",)), lambda ws, cfg, _: _seed_records(ws, records=[
        _record("wide", "Wide content", _WIDE_ANSWER),
    ], notes=[_note("mob-note", "Mobile note")])) as ws:
        page = ws.open_mobile_page((390, 844), path=None)
        sockets = _capture_watch(page)
        page.goto(ws.url)
        pane = _open_explainer(page)
        _wait_socket(page, "/ws/explain")
        _send_explain(sockets[0], "explain_update", new_event={
            "id": "mob-rem", "role": "assistant", "text": "Sent remediation card check",
            "proposals": [{
                "kind": "remediation_draft", "proposal_id": "p-sent", "status": "sent",
                "payload": {"target_sid": "cd5646130000", "summary": "Card summary", "command": "Sent command"},
            }],
        })
        assert page.evaluate("[innerWidth, matchMedia('(pointer: coarse)').matches]") == [390, True]
        answer = _answer(page, "wide")
        expect(answer).to_contain_text("Nonwrapping cell value")
        rem_ta = pane.locator('[data-proposal-id="p-sent"] textarea.ex-rem-cmd')
        expect(rem_ta).to_be_visible()
        expect(rem_ta).to_have_css("font-size", "12px")
        assert rem_ta.evaluate("el => el.readOnly") is True
        note_ta = pane.locator('[data-ev-id="mob-note"] textarea.ex-note-edit')
        expect(note_ta).to_be_visible()
        expect(note_ta).to_have_css("font-size", "12px")
        for selector in (".tp-tablewrap", ".tp-mathblock", ".ex-math-wide"):
            wrapper = answer.locator(selector)
            expect(wrapper).to_be_visible()
            scroll = wrapper.evaluate("""el => {
                const before = el.scrollLeft;
                el.scrollLeft = 100;
                return [el.clientWidth, el.scrollWidth, getComputedStyle(el).overflowX, el.scrollLeft - before];
            }""")
            assert 0 < scroll[0] < scroll[1] and scroll[2] in ("auto", "scroll") and scroll[3] > 0, (selector, scroll)
        widths = pane.evaluate("""el => [document.documentElement, el, el.querySelector('.ex-flow'),
            el.querySelector('.cc-flow-inner')].map(e => [e.clientWidth, e.scrollWidth])""")
        assert all(0 < scroll <= width <= 390 for width, scroll in widths), widths
        assert answer.locator(".katex").count() == 2

        settings_button = pane.locator('[data-action="explainer-settings"]')
        settings_button.tap()
        settings = pane.locator('[data-role="explainer-settings"]')
        auto_compact = settings.get_by_role("button", name="自动压缩")
        expect(auto_compact).to_have_attribute("aria-pressed", "true")
        expect(auto_compact).to_have_attribute("title", re.compile("服务面板「策略」页"))
        expect(settings).to_contain_text("服务面板「策略」页")
        expect(settings).to_contain_text("DISABLE_AUTO_COMPACT=1")
        expect(settings).not_to_contain_text(re.compile(r"服务面板「模型」页|850|连续增长"))
        for control in (settings_button, auto_compact):
            box = control.bounding_box()
            assert box and min(box["width"], box["height"]) >= 44, (control, box)
        send_box = pane.locator(_SEND).bounding_box()
        assert send_box and 30 <= send_box["height"] <= 36 and send_box["width"] >= 30, send_box
        retry_box = answer.locator('[data-action="retry-turn"]').bounding_box()
        assert retry_box and 24 <= retry_box["height"] <= 30, retry_box
        expect(pane.locator(_DRAFT)).to_have_css("font-size", "13px")
        for field in (pane.locator('[data-role="explainer-search"]'), settings.locator('[data-role="vault-dir"]')):
            expect(field).to_have_css("font-size", "16px")
        # Mobile hoists route-menu and peer-inquiry into the right side of top .ex-bar so .ex-comp-bar fits on 1 single row.
        mob_geo = pane.evaluate("""() => {
            const bar = document.querySelector('#explainer-panel .ex-bar');
            const compBar = document.querySelector('#explainer-panel .ex-comp-bar');
            const route = bar?.querySelector('[data-action="route-menu"]');
            const peer = bar?.querySelector('[data-action="peer-inquiry"]');
            const compButtons = [...(compBar?.querySelectorAll('button') ?? [])].filter(b => b.offsetWidth > 0);
            const tops = compButtons.map(b => Math.round(b.getBoundingClientRect().top));
            const barRect = bar?.getBoundingClientRect();
            const peerRect = peer?.getBoundingClientRect();
            const routeRect = route?.getBoundingClientRect();
            return {
                routeInTopBar: Boolean(route),
                peerInTopBar: Boolean(peer),
                singleRowCompBar: tops.length >= 4 && (Math.max(...tops) - Math.min(...tops)) <= 2,
                topBarFits: Boolean(barRect && bar.scrollWidth <= bar.clientWidth + 2),
                routeRightOfTabs: Boolean(routeRect && peerRect && routeRect.left < peerRect.left),
            };
        }""")
        assert mob_geo == {
            "routeInTopBar": True,
            "peerInTopBar": True,
            "singleRowCompBar": True,
            "topBarFits": True,
            "routeRightOfTabs": True,
        }, mob_geo
        for before, after in ((True, False), (False, True)):
            expect(auto_compact).to_have_attribute("aria-pressed", str(before).lower())
            result, sent = _post(page, "/api/explain/config", auto_compact.tap)
            assert result["compaction_enabled"] is sent["compaction_enabled"] is after
            expect(auto_compact).to_have_attribute("aria-pressed", str(after).lower())
        settings_button.tap()
        for action, role, selector in (("route-menu", "route-menu", ".ex-route-opts button"),
                                       ("context-picker", "context-picker", '[data-role="context-dir"]')):
            trigger = pane.locator(f'[data-action="{action}"]')
            trigger.tap()
            menu = pane.locator(f'[data-role="{role}"]')
            expect(menu).to_be_visible()
            expect(menu).to_have_css("position", "absolute")
            fields = menu.locator(selector)
            if action == "context-picker":
                expect(fields).to_have_css("font-size", "16px")
            else:
                boxes = fields.evaluate_all("els => els.map(el => el.getBoundingClientRect().height)")
                assert boxes and min(boxes) >= 44, boxes
            trigger.tap()
            expect(menu).to_be_hidden()


def test_detached_explainer_stream_is_centered_at_1440(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(enable=("explainer",)) as ws:
        page = ws.open_page((1440, 900), path="/?win=explain")
        flow = page.locator(".ex-flow")
        inner = page.locator(".cc-flow-inner")
        expect(inner).to_be_visible()
        a, b = flow.bounding_box(), inner.bounding_box()
        assert page.evaluate("innerWidth") == 1440
        assert a and b and a["width"] > 920 and 0 < b["width"] <= 920, (a, b)
        assert abs((a["x"] + a["width"] / 2) - (b["x"] + b["width"] / 2)) <= 1, (a, b)


def test_desktop_narrow_explainer_pane_uses_top_controls_and_single_row_composer(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(enable=("explainer",)) as ws:
        page = ws.open_page((1440, 900))
        expect_terminal_connected(page)
        pane = _open_explainer(page)
        # Shrink the docked desktop explainer pane to 414px (while viewport stays 1440px fine-pointer desktop).
        page.evaluate("""() => {
            const panel = document.getElementById('explainer-panel');
            panel.style.width = '414px';
            panel.style.maxWidth = '414px';
        }""")
        page.wait_for_function(
            "() => document.querySelector('#explainer-panel .ex-bar [data-action=\"route-menu\"]') !== null",
            timeout=4000,
        )
        narrow_geo = pane.evaluate("""() => {
            const bar = document.querySelector('#explainer-panel .ex-bar');
            const compBar = document.querySelector('#explainer-panel .ex-comp-bar');
            const route = bar?.querySelector('[data-action="route-menu"]');
            const peer = bar?.querySelector('[data-action="peer-inquiry"]');
            const compButtons = [...(compBar?.querySelectorAll('button') ?? [])].filter((b) => b.offsetWidth > 0);
            const tops = compButtons.map((b) => Math.round(b.getBoundingClientRect().top));
            const barRect = bar?.getBoundingClientRect();
            return {
                viewportW: window.innerWidth,
                paneW: Math.round(document.getElementById('explainer-panel').getBoundingClientRect().width),
                barHeight: Math.round(barRect.height),
                routeInTopBar: Boolean(route),
                peerInTopBar: Boolean(peer),
                singleRowCompBar: tops.length >= 4 && (Math.max(...tops) - Math.min(...tops)) <= 2,
                topBarFits: Boolean(barRect && bar.scrollWidth <= bar.clientWidth + 2),
            };
        }""")
        assert narrow_geo["viewportW"] == 1440 and 400 <= narrow_geo["paneW"] <= 430, narrow_geo
        assert narrow_geo["barHeight"] <= 38, narrow_geo  # keeps desktop 36px header height (not mobile 44px)
        assert narrow_geo["routeInTopBar"] and narrow_geo["peerInTopBar"], narrow_geo
        assert narrow_geo["singleRowCompBar"] and narrow_geo["topBarFits"], narrow_geo

        # Opening route menu drops cleanly below the 36px top bar.
        pane.locator('[data-action="route-menu"]').click()
        menu = pane.locator('[data-role="route-menu"]')
        expect(menu).to_be_visible()
        menu_top = page.evaluate("""() => {
            const bar = document.querySelector('#explainer-panel .ex-bar').getBoundingClientRect();
            const m = document.querySelector('#explainer-panel [data-role="route-menu"]').getBoundingClientRect();
            return { barBottom: Math.round(bar.bottom), menuTop: Math.round(m.top) };
        }""")
        assert menu_top["menuTop"] >= menu_top["barBottom"], menu_top
        pane.locator('[data-action="route-menu"]').click()
        expect(menu).to_be_hidden()

        # Widening the pane >= 640px returns route-menu and peer-inquiry cleanly to the bottom composer bar.
        page.evaluate("""() => {
            const panel = document.getElementById('explainer-panel');
            panel.style.width = '720px';
            panel.style.maxWidth = '720px';
        }""")
        page.wait_for_function(
            "() => document.querySelector('#explainer-panel .ex-comp-bar [data-action=\"route-menu\"]') !== null",
            timeout=4000,
        )
        wide_geo = pane.evaluate("""() => {
            const compBar = document.querySelector('#explainer-panel .ex-comp-bar');
            const compButtons = [...(compBar?.querySelectorAll('button') ?? [])].filter((b) => b.offsetWidth > 0);
            const tops = compButtons.map((b) => Math.round(b.getBoundingClientRect().top));
            return {
                routeInCompBar: Boolean(compBar?.querySelector('[data-action="route-menu"]')),
                peerInCompBar: Boolean(compBar?.querySelector('[data-action="peer-inquiry"]')),
                singleRowCompBar: tops.length >= 6 && (Math.max(...tops) - Math.min(...tops)) <= 2,
            };
        }""")
        assert wide_geo == {"routeInCompBar": True, "peerInCompBar": True, "singleRowCompBar": True}, wide_geo


def _alt_drag(page, start, end):
    page.mouse.move(*start)
    page.keyboard.down("Alt")
    try:
        page.mouse.down()
        try:
            page.mouse.move(*end, steps=8)
        finally:
            page.mouse.up()
    finally:
        page.keyboard.up("Alt")


@pytest.mark.parametrize("suffix", ["md", "html"], ids=["parent", "sandbox"])
def test_real_alt_drag_only_pure_preview_has_document_provenance(edge_workspace, suffix):
    from playwright.sync_api import expect

    with edge_workspace(enable=("explainer", "documents")) as ws:
        name = f"selection.{suffix}"
        marker = "Preview words for selection"
        ws.write_document(name, marker)
        page = ws.open_page()
        expect_terminal_connected(page)
        page.locator(f'button[data-rel="{name}"]').click()
        frame = page.locator("#preview-frame")
        if suffix == "html":
            expect(frame).to_have_attribute("sandbox", "allow-scripts")
            text = frame.content_frame.get_by_text(marker, exact=True)
        else:
            text = page.locator('#preview-pane [data-role="preview-rendered"]').get_by_text(marker, exact=True)
        expect(text).to_be_visible()
        box = text.bounding_box()
        assert box and box["width"] > 175
        with page.expect_response(lambda res: urlsplit(res.url).path == "/api/explain/preview/resolve"
                                  and res.request.method == "POST") as resolve:
            _alt_drag(page, (box["x"] + 2, box["y"] + 2), (box["x"] + 220, box["y"] + box["height"] + 16))
        assert resolve.value.ok and resolve.value.request.post_data_json == {"kind": "workspace_file", "rel_path": name}
        quote = page.locator(".ex-quote-t")
        expect(quote).to_contain_text(f"{name} [框选]")
        expect(quote).to_contain_text(marker)
        expect(page.locator("[data-preview-candidates]")).to_be_attached()

        # First drag opens the explainer and changes the grid. Read the new bounds.
        box = text.bounding_box()
        explain = page.locator("#explainer-panel").bounding_box()
        assert box and explain
        resolves = []
        page.on("request", lambda req: resolves.append(req.url) if urlsplit(req.url).path == "/api/explain/preview/resolve" else None)
        _alt_drag(page, (explain["x"] + 16, box["y"] + 2), (box["x"] + 175, box["y"] + box["height"] + 16))
        expect(quote).to_contain_text("屏幕框选")
        expect(quote).to_contain_text(marker)
        expect(quote).not_to_contain_text(name)
        expect(page.locator("[data-preview-candidates]")).to_have_count(0)
        assert resolves == []


def _contrast(foreground, background):
    def luminance(channels):
        linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in channels]
        return sum(v * weight for v, weight in zip(linear, (.2126, .7152, .0722)))

    a, b = sorted((luminance(foreground), luminance(background)))
    return (b + .05) / (a + .05)


def test_voice_overlay_visual_viewport_real_socket_phase_contrast_and_escape(edge_workspace):
    from playwright.sync_api import expect

    def config(_ws, settings, _url):
        settings["voice"]["caffeinate"] = False

    with _settings(edge_workspace(enable=("voice",)), config) as ws:
        page = ws.open_mobile_page((390, 844), path=None)
        upstream_states = []

        def relay_voice(client):
            server = client.connect_to_server()

            def receive(raw):
                msg = json.loads(raw) if isinstance(raw, str) else {}
                if msg.get("type") == "state":
                    upstream_states.append(msg["state"])
                    # Simulate host phases at the public wire boundary, retaining the real handshake.
                    msg["state"]["sessions"] = [
                        {"name": "Idle fixture", "phase": "idle"},
                        {"name": "Question fixture", "pending_tool": "AskUserQuestion"},
                        {"name": "Approval fixture", "pending_approvals": [{"tool_name": "Read"}]},
                    ]
                    raw = json.dumps(msg)
                client.send(raw)

            server.on_message(receive)

        page.route_web_socket(re.compile(r"/ws/voice$"), relay_voice)
        page.goto(ws.url)
        toggle = page.locator("#toggle-voice")
        expect(toggle).to_be_visible()
        with page.expect_event("websocket", predicate=lambda sock: urlsplit(sock.url).path == "/ws/voice") as opening:
            toggle.tap()
        socket = opening.value
        overlay = page.locator(".vc-root")
        expect(overlay).to_be_visible()
        expect(overlay).to_have_css("position", "fixed")
        expect(overlay).to_have_css("z-index", "52")
        _wait_socket(page, "/ws/voice")
        assert any(frame["direction"] == "sent" and urlsplit(frame["url"]).path == "/ws/voice"
                   and json.loads(frame["data"]) == {"type": "hello", "client": "web", "mode": "standby", "backend": "auto"}
                   for frame in ws.frames(page))
        standby = overlay.locator(".vc-status-pill")
        expect(overlay).to_have_attribute("data-status", "standby")
        expect(standby).to_have_text("待命中")
        expect(standby).to_be_visible()
        idle = overlay.locator(".vc-sess-chip.st-idle")
        question = overlay.locator(".vc-sess-chip.st-question")
        approval = overlay.locator(".vc-sess-chip.st-approval")
        expect(idle).to_have_text("Idle fixture空闲")
        expect(question).to_have_text("Question fixture提问中")
        expect(approval).to_have_text("Approval fixture等审批")
        assert upstream_states
        colors = [chip.evaluate("""el => {
            const cx = document.createElement('canvas').getContext('2d');
            const rgb = value => {
                cx.clearRect(0, 0, 1, 1); cx.fillStyle = value; cx.fillRect(0, 0, 1, 1);
                return Array.from(cx.getImageData(0, 0, 1, 1).data, x => x / 255).slice(0, 3);
            };
            const standby = el.classList.contains('vc-status-pill');
            const label = el.querySelector(standby ? '.vc-status-text' : '.vc-sess-st');
            const led = el.querySelector(standby ? '.vc-status-led' : '.vc-sess-dot');
            const backdrop = standby ? el.closest('.vc-deck') : el;
            return [rgb(getComputedStyle(label).color), rgb(getComputedStyle(backdrop).backgroundColor),
                rgb(getComputedStyle(led).backgroundColor)];
        }""") for chip in (standby, idle, question, approval)]
        assert all(_contrast(fg, bg) >= 4.5 for fg, bg, _ in colors), colors
        assert len({tuple(led) for _, _, led in colors}) == 4, colors
        assert all(left != right for left, right in zip(colors[2], colors[3])), colors

        initial = overlay.bounding_box()
        assert initial and round(initial["height"]) == page.evaluate("Math.round(visualViewport.height)")
        # Headless Edge has no OS keyboard; exercise offset and shrink on the native event target.
        page.evaluate("""() => {
            Object.defineProperties(visualViewport, {offsetTop: {value: 27}, height: {value: 481}});
            visualViewport.dispatchEvent(new Event('resize'));
        }""")
        expect(overlay).to_have_css("top", "27px")
        expect(overlay).to_have_css("height", "481px")
        assert overlay.bounding_box() == {"x": 0, "y": 27, "width": 390, "height": 481}
        with socket.expect_event("close"):
            page.keyboard.press("Escape")
        expect(overlay).to_be_hidden()
        expect(toggle).to_have_attribute("aria-pressed", "false")
        _wait_socket(page, "/ws/voice", 3)
        assert socket.is_closed()
