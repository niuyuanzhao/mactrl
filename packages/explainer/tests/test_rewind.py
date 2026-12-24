"""Trying a question again goes back to it: the page and the model both lose everything after it.

A stub Claude CLI keeps real session logs (including ``--fork-session --resume-session-at``) and reports which
earlier questions and answers each prompt could see, so the page and the model's context are checked together.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
from pathlib import Path
import sys
from typing import Any

import pytest
from tornado.httpclient import AsyncHTTPClient
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpexplainer.bundle import ExplainerBundle
from mpexplainer.rewind import go_back, later_turns, left_turns, settle, versions_now
from mptranscripts.bundle import TranscriptsBundle
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig

_FETCH = {"Sec-Fetch-Site": "same-origin"}

_STUB = r'''
import json, os, re, sys, uuid
if "--version" in sys.argv[1:]:
    print("2.1.320 (Claude Code)")
    sys.exit(0)
argv = sys.argv[1:]
flag = lambda name: argv[argv.index(name) + 1] if name in argv else ""
folder = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", re.sub(r"[^a-zA-Z0-9]", "-", os.path.realpath(os.getcwd()))[:200])
os.makedirs(folder, exist_ok=True)
log = lambda sid: os.path.join(folder, sid + ".jsonl")
rows = lambda sid: [json.loads(x) for x in open(log(sid), encoding="utf-8")] if os.path.isfile(log(sid)) else []
sid = flag("--resume") or flag("--session-id")
if sid != str(uuid.UUID(sid)):  # the CLI refuses an id without dashes
    sys.exit("Error: Invalid session ID. Must be a valid UUID.")
if "--fork-session" in argv:
    kept = []
    for row in rows(sid):
        kept.append(row)
        if row["uuid"] == flag("--resume-session-at"):
            break
    sid = str(uuid.uuid4())
    with open(log(sid), "w", encoding="utf-8") as fh:
        fh.writelines(json.dumps({**row, "sessionId": sid}) + "\n" for row in kept)

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

def chain():
    by_id = {r["uuid"]: r for r in rows(sid)}
    out, at = [], list(by_id)[-1] if by_id else None
    while at in by_id:
        out.append(by_id[at])
        at = by_id[at].get("parentUuid")
    return out[::-1]

def said(row):
    content = row["message"]["content"]
    text = content if isinstance(content, str) else "".join(b.get("text", "") for b in content)
    return text.rsplit("Question: ", 1)[-1]

for raw in sys.stdin:
    frame = json.loads(raw)
    if frame.get("type") == "control_request":
        sub = frame["request"].get("subtype")
        emit({"type": "control_response", "response": {"subtype": "success", "request_id": frame["request_id"], "response": {}}})
        if sub == "initialize":
            emit({"type": "system", "subtype": "init", "session_id": sid, "model": "stub"})
        elif sub == "interrupt":
            emit({"type": "result", "subtype": "interrupted", "is_error": True, "result": "interrupted", "session_id": sid})
        continue
    if frame.get("type") != "user":
        continue
    content = frame["message"]["content"]
    text = content if isinstance(content, str) else " ".join(b.get("text", "") for b in content)
    before = chain()
    with open(os.environ["STUB_DUMP"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"asked": text.rsplit("Question: ", 1)[-1], "sees": [said(r) for r in before],
                             "prior_in_prompt": "Prior included" in text}) + "\n")
    count = sum(1 for _ in open(os.environ["STUB_DUMP"], encoding="utf-8"))
    mode = open(os.environ["STUB_MODE"], encoding="utf-8").read() if os.path.isfile(os.environ["STUB_MODE"]) else ""
    if mode == "hang":
        emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}})
        continue
    if mode == "fail":
        emit({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "boom", "session_id": sid})
        continue
    reply = "A%d(%s)" % (count, text.rsplit("Question: ", 1)[-1])
    u, a = str(uuid.uuid4()), str(uuid.uuid4())
    with open(log(sid), "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "user", "uuid": u, "parentUuid": before[-1]["uuid"] if before else None,
                             "sessionId": sid, "message": {"role": "user", "content": text}}) + "\n")
        fh.write(json.dumps({"type": "assistant", "uuid": a, "parentUuid": u, "sessionId": sid,
                             "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]}}) + "\n")
    emit({"type": "user", "isReplay": True, "uuid": u, "message": {"role": "user", "content": text}})
    emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}})
    emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": reply}}})
    emit({"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}})
    emit({"type": "assistant", "uuid": a, "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]}})
    emit({"type": "result", "subtype": "success", "is_error": False, "result": reply, "session_id": sid})
'''


class _Config(WorkspaceConfig):
    bundle_settings: dict[str, Any] = {}


class _Page:
    """The explainer as the browser and the model see it."""

    def __init__(self, tmp: Path, bundle: ExplainerBundle, http: AsyncHTTPClient, base: str) -> None:
        self.tmp, self.bundle, self.http, self.base = tmp, bundle, http, base

    async def post(self, path: str, **body: Any) -> tuple[int, dict[str, Any]]:
        resp = await self.http.fetch(self.base + path, method="POST", raise_error=False, request_timeout=20,
                                     headers={**_FETCH, "Content-Type": "application/json"}, body=json.dumps(body))
        return resp.code, json.loads(resp.body or b"{}")

    async def ask(self, question: str) -> str:
        code, body = await self.post("/api/explain/ask", question=question)
        assert code == 200 and body["ok"] is True, body
        return body["turn_id"]

    async def retry(self, turn_id: str, *, background: bool = False) -> dict[str, Any]:
        code, body = await self.post("/api/explain/turn/retry", turn_id=turn_id, background=background)
        assert code == 200, body
        return body

    async def show(self, turn_id: str, version: int) -> int:
        return (await self.post("/api/explain/turn/attempt", turn_id=turn_id, version=version))[0]

    async def session(self) -> dict[str, Any]:
        return json.loads((await self.http.fetch(self.base + "/api/explain/session", headers=_FETCH)).body)

    async def lines(self) -> list[str]:
        """Every question and answer on the page, in order."""
        return [e["text"] for e in (await self.session())["events"] if e["role"] in ("user", "assistant")]

    async def later(self, turn_id: str) -> dict[int, int]:
        event = next(e for e in (await self.session())["events"] if e["id"] == f"{turn_id}:assistant")
        return {a["version_num"]: a["later_turns"] for a in event["attempts_meta"]}

    def mode(self, mode: str) -> None:
        (self.tmp / "mode").write_text(mode, encoding="utf-8")

    def last_prompt(self) -> dict[str, Any]:
        return json.loads((self.tmp / "dump.jsonl").read_text(encoding="utf-8").splitlines()[-1])


@asynccontextmanager
async def _open(tmp_path: Path) -> AsyncIterator[_Page]:
    tmp = tmp_path.resolve()
    for name in ("docs", "state", "cache", "bin", "claude"):
        (tmp / name).mkdir(exist_ok=True)
    cli = tmp / "bin" / "claude"
    cli.write_text(f"#!{sys.executable}\n" + _STUB, encoding="utf-8")
    cli.chmod(0o755)
    config = _Config(
        docs_root=tmp / "docs", state_dir=tmp / "state", cache_dir=tmp / "cache", tmux_socket=f"mp-rewind-{tmp.name}",
        bundle_settings={
            "explainer": {"claude_bin": str(cli), "pin_binary": False, "turn_timeout_s": 15,
                          "env": {"STUB_DUMP": str(tmp / "dump.jsonl"), "STUB_MODE": str(tmp / "mode")}},
            "transcripts": {"claude_config_dir": str(tmp / "claude")},
        },
    )
    transcripts = TranscriptsBundle.from_workspace_config(config)
    bundle = ExplainerBundle.from_workspace_config(config, transcript_port=transcripts.store)
    socks = bind_sockets(0, address="127.0.0.1")
    base = f"http://127.0.0.1:{socks[0].getsockname()[1]}"
    config.allowed_origins.add(base)
    app = create_workspace_app(config, bundles=(transcripts, bundle))
    server = HTTPServer(app)
    server.add_sockets(socks)
    http = AsyncHTTPClient(force_instance=True)
    try:
        yield _Page(tmp, bundle, http, base)
    finally:
        server.stop()
        await asyncio.wait_for(server.close_all_connections(), 5)
        http.close()
        close_workspace_app(app)
        bundle.close()
        transcripts.close()


def test_retry_goes_back_on_the_page_and_in_the_model_and_versions_keep_their_later_turns(tmp_path: Path) -> None:
    async def first_run() -> str:
        async with _open(tmp_path) as page:
            await page.ask("one")
            two = await page.ask("two")
            await page.ask("three")
            await page.ask("four")
            assert (await page.lines()) == ["one", "A1(one)", "two", "A2(two)", "three", "A3(three)", "four", "A4(four)"]

            await page.retry(two)
            assert page.last_prompt() == {"asked": "two", "sees": ["one", "A1(one)"], "prior_in_prompt": False}
            assert (await page.lines()) == ["one", "A1(one)", "two", "A5(two)"]
            assert (await page.later(two)) == {1: 2, 2: 0}
            assert (await page.session())["total"] == 4

            await page.ask("five")
            assert page.last_prompt()["sees"] == ["one", "A1(one)", "two", "A5(two)"]
            assert (await page.lines())[-2:] == ["five", "A6(five)"]

            assert await page.show(two, 1) == 200
            assert (await page.lines()) == ["one", "A1(one)", "two", "A2(two)", "three", "A3(three)", "four", "A4(four)"]
            assert (await page.later(two)) == {1: 0, 2: 1}
            await page.ask("six")
            assert page.last_prompt()["sees"] == ["one", "A1(one)", "two", "A2(two)", "three", "A3(three)", "four", "A4(four)"]
            return two

    async def after_restart(two: str) -> None:
        async with _open(tmp_path) as page:
            await page.ask("seven")
            assert page.last_prompt()["sees"] == [
                "one", "A1(one)", "two", "A2(two)", "three", "A3(three)", "four", "A4(four)", "six", "A7(six)"]
            assert await page.show(two, 2) == 200
            assert (await page.lines()) == ["one", "A1(one)", "two", "A5(two)", "five", "A6(five)"]
            assert (await page.later(two)) == {1: 4, 2: 0}
            await page.ask("eight")
            assert page.last_prompt()["sees"] == ["one", "A1(one)", "two", "A5(two)", "five", "A6(five)"]

    asyncio.run(after_restart(asyncio.run(first_run())))


def test_going_back_twice_keeps_both_ways_back(tmp_path: Path) -> None:
    async def run() -> None:
        async with _open(tmp_path) as page:
            one = await page.ask("one")
            two = await page.ask("two")
            await page.ask("three")
            await page.retry(two)
            await page.retry(one)
            assert (await page.lines()) == ["one", "A5(one)"]
            assert page.last_prompt()["sees"] == []
            assert (await page.later(one)) == {1: 1, 2: 0}, "the third question belongs to the first answer to two"
            code, body = await page.post("/api/explain/turn/retry", turn_id=two, background=False)
            assert code == 404, body
            await page.show(one, 1)
            assert (await page.lines()) == ["one", "A1(one)", "two", "A4(two)"]
            await page.show(two, 1)
            assert (await page.lines()) == ["one", "A1(one)", "two", "A2(two)", "three", "A3(three)"]

    asyncio.run(run())


@pytest.mark.parametrize("ending", ["fail", "cancel", "restart"])
def test_a_retry_without_an_answer_brings_the_earlier_answer_and_its_later_turns_back(tmp_path: Path, ending: str) -> None:
    before = ["one", "A1(one)", "two", "A2(two)", "three", "A3(three)"]

    async def check(page: _Page) -> None:
        page.mode("")
        assert (await page.lines()) == before
        await page.ask("four")
        assert page.last_prompt()["sees"] == before

    async def run() -> bytes:
        async with _open(tmp_path) as page:
            await page.ask("one")
            two = await page.ask("two")
            await page.ask("three")
            page.mode("fail" if ending == "fail" else "hang")
            started = await page.retry(two, background=ending != "fail")
            if ending == "fail":
                await check(page)
                return b""
            assert (await page.lines()) == ["one", "A1(one)", "two", ""], "the old answer leaves while the new one is written"
            assert (await page.session())["events"][-1]["status"] == "running"
            assert await page.show(two, 1) == 409
            await _until(page.bundle.runtime.is_busy)
            if ending == "restart":
                page.bundle._persist_state()
                return page.bundle._state_file.read_bytes()
            await page.post("/api/explain/job/cancel", job_id=started["job"]["job_id"])
            await _until(lambda: not page.bundle._running and not page.bundle._eid_turn_lock("main").locked())
            await check(page)
            return b""

    async def reopen() -> None:
        async with _open(tmp_path) as page:
            await check(page)

    at_the_stop = asyncio.run(run())
    if ending == "restart":
        assert b'"went_back_from"' in at_the_stop
        next((tmp_path / "state").rglob("explainer-state.json")).write_bytes(at_the_stop)
        asyncio.run(reopen())


async def _until(done: Any) -> None:
    for _ in range(200):
        if done():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out")


def test_the_page_hears_that_a_question_started_and_note_cards_follow_their_version(tmp_path: Path) -> None:
    async def run() -> None:
        async with _open(tmp_path) as page:
            sub = page.bundle.engine.subscribe()
            one = await page.ask("one")
            two = await page.ask("two")
            reasons = []
            while True:
                try:
                    event = await sub.get(timeout=0.2)
                except TimeoutError:
                    break
                if event.event == "explain_stream_refresh":
                    reasons.append(event.data["reason"])
            assert reasons == ["turn_started", "turn_completed"] * 2

            for tid, name in ((one, "First"), (two, "Second")):
                page.bundle._stage_note_draft(name, rel_path=f"Math/{name}.md", content="x", title=name)
                page.bundle._note_drafts[name]["turn_id"] = tid
            cards = lambda session: [e["id"] for e in session["events"] if e["role"] == "note_proposal"]  # noqa: E731
            assert len(cards(await page.session())) == 2
            await page.retry(one)
            assert cards(await page.session()) == []
            assert (await page.session())["meta"]["message_count"] == 2
            await page.show(one, 1)
            assert len(cards(await page.session())) == 2

    asyncio.run(run())


def _turn(tid: str, *attempts: str, **extra: Any) -> dict[str, Any]:
    return {"turn_id": tid, "active_attempt_id": attempts[-1],
            "attempts": [{"attempt_id": a, "status": "done"} for a in attempts], **extra}


def test_a_question_waiting_behind_a_failed_retry_stays_on_the_page() -> None:
    one, two = _turn("one", "a1"), _turn("two", "b1")
    records = [one, two]
    go_back(records, one, "a2")
    one["attempts"].append({"attempt_id": "a2", "status": "running"})
    assert left_turns(records) == {"two"}
    waiting = _turn("waiting", "c1", on_attempts=versions_now(records))
    records.append(waiting)
    assert left_turns(records) == {"two"}
    one["attempts"][-1]["status"] = "failed"
    settle(records, one, "a2", answered=False)
    assert one["active_attempt_id"] == "a1" and "went_back_from" not in one
    assert left_turns(records) == set()
    assert later_turns(records, deleted=set()) == {}


def test_retrying_a_failed_question_that_fails_again_keeps_the_later_turns() -> None:
    one, two = _turn("one", "a1"), _turn("two", "b1")
    one["attempts"][0]["status"] = "failed"
    records = [one, two]
    go_back(records, one, "a2")
    one["attempts"].append({"attempt_id": "a2", "status": "failed"})
    settle(records, one, "a2", answered=False)
    assert one["active_attempt_id"] == "a2"
    assert left_turns(records) == set()
