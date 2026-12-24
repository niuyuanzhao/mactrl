"""Auto-mode HTTP surface: yolonot bridge (fake binary), loopback ticketed callbacks, systemone, safeguards."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from mpgateway.automode_bridge import TicketBook, build_automode_router
from mpgateway.plugins import load_plugin_bundle

ASK = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                              "permissionDecisionReason": "needs review"}}


def _yolonot(tmp_path: Path, behaviour: str) -> str:
    """A fake yolonot that records its env and stdin, then answers per ``behaviour``."""
    script = tmp_path / "yolonot"
    script.write_text(f"""#!{sys.executable}
import json, os, sys, time
data = sys.stdin.read()
log = os.path.join(os.path.dirname(os.environ["YOLONOT_DIR"]), "calls.jsonl")
with open(log, "a") as fh:
    fh.write(json.dumps({{"env": {{k: os.environ.get(k) for k in ("LLM_URL", "LLM_MODEL", "LLM_TIMEOUT",
                                                                 "YOLONOT_PARENT_TICKET", "YOLONOT_DIR", "HOME",
                                                                 "YOLONOT_FORCE_SESSION_ID")}},
                          "stdin": data, "secret_env": os.environ.get("UPSTREAM_KEY")}}) + "\\n")
mode = {behaviour!r}
if mode == "ask":
    print(json.dumps({json.dumps(ASK)}))
elif mode == "allow":
    print('{{"hookSpecificOutput":{{"hookEventName":"PreToolUse","permissionDecision":"allow"}}}}')
elif mode == "fail":
    sys.exit(3)
elif mode == "garbage":
    print("not json")
elif mode == "slow":
    time.sleep(30)
elif mode == "reads":
    path = json.loads(data)["tool_input"]["command"].split()[-1].replace("~", os.environ["HOME"])
    if not os.path.exists(path):
        time.sleep(30)
    print(json.dumps({{"hookSpecificOutput": {{"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                              "permissionDecisionReason": open(path).read()}}}}))
""")
    script.chmod(0o700)
    return str(script)


class _Decision:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.calls: list[Any] = []
        self.danger = 0.0

    async def systemone(self, body: Any, policy: Any) -> tuple[int, dict]:
        self.calls.append(body)
        return 200, {"answers": {"risk": {"choice": "low", "probabilities": {"high": self.danger}}}, "model": policy["model"]}

    async def native_block(self, body: Any, policy: Any) -> None:
        return None


def _app(tmp_path: Path, behaviour: str, *, decision: Any = None, trusted: tuple[str, ...] = (),
         tickets: TicketBook | None = None, log_max_bytes: int | None = None,
         log_keep_lines: int | None = None, script_roots: tuple[str, ...] = ()) -> tuple[Any, Any, list]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    policy = tmp_path / "decision-policy.json"
    policy.write_text(json.dumps({"model": "decision-x", "yolonot_systemone": {"bridge_timeout_s": 5.0}}))
    bundle = load_plugin_bundle(decision_policy_path=policy, decision_client=decision)
    routed: list[tuple[str, dict, dict, str, str | None]] = []

    async def run_route(route, payload, headers, dialect, *, automode_protocol=None):
        routed.append((route, payload, dict(headers), dialect, automode_protocol))
        return JSONResponse({"type": "message", "role": "assistant", "stop_reason": "end_turn", "content": [
            {"type": "thinking", "thinking": "hidden"},
            {"type": "text", "text": '```json\n{"decision":"allow","short":"s","reasoning":"r","risk":"low"}\n```'}]})

    data = tmp_path / "data"
    router = build_automode_router(bundle, run_route=run_route, data_dir=data, callback_base_url="http://127.0.0.1:1",
                                   yolonot_binary=_yolonot(tmp_path, behaviour), trusted_host_patterns=trusted,
                                   tickets=tickets, log_max_bytes=log_max_bytes, log_keep_lines=log_keep_lines,
                                   script_roots=script_roots)
    app = FastAPI()
    app.include_router(router)
    return app, bundle, routed


def _client(app: Any, host: str = "127.0.0.1") -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(host, 5555)), base_url="http://gw.test")


def _post(app: Any, path: str, body: Any, host: str = "127.0.0.1", headers: dict | None = None) -> httpx.Response:
    async def go():
        async with _client(app, host) as c:
            return await c.post(path, content=json.dumps(body).encode(), headers=headers or {})

    return asyncio.run(go())


HOOK = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ssh labhost7 nvidia-smi"},
        "cwd": "/work"}


def test_bridge_returns_yolonot_verdict_with_isolated_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("UPSTREAM_KEY", "must-not-leak")
    app, bundle, _ = _app(tmp_path, "allow")
    reply = _post(app, "/api/auto-mode-bridge", HOOK)
    assert reply.status_code == 200 and reply.json()["hookSpecificOutput"]["permissionDecision"] == "allow"
    call = json.loads((tmp_path / "data" / "calls.jsonl").read_text().splitlines()[0])
    env = call["env"]
    assert env["HOME"] == str(tmp_path / "data") and env["LLM_MODEL"] == "automode-classifier"
    assert env["LLM_URL"].startswith("http://127.0.0.1:1/internal-anthropic-shim/_lease/")
    assert env["LLM_URL"].endswith(env["YOLONOT_PARENT_TICKET"] + "/v1/messages")
    assert call["secret_env"] is None and json.loads(call["stdin"]) == HOOK
    seeded = json.loads((tmp_path / "data" / ".yolonot" / "config.json").read_text())
    assert seeded["models"]["decision1"]["url"] == "http://127.0.0.1:1/internal-anthropic-shim/v1/systemone"
    assert seeded["models"]["decision1"]["model"] == "decision-x"
    assert bundle.routes_views()["automode"]["bridge"]["live_tickets"] == 0, "ticket revoked after the hook"


def test_bridge_startup_retains_and_scrubs_the_decision_log(tmp_path: Path) -> None:
    _, bundle, _ = _app(tmp_path, "allow", log_max_bytes=100, log_keep_lines=5)
    log = tmp_path / "data" / ".yolonot" / "decisions.jsonl"
    lines = [json.dumps({"n": i}).encode() + b"\n" for i in range(20)]
    lines.append(b'{"command":"export API_KEY=synthetic-log-secret"}\n')
    log.write_bytes(b"".join(lines))

    async def run() -> None:
        await bundle.start()
        try:
            async with asyncio.timeout(2):
                while not (result := bundle.bridge_status()["housekeeping"]):
                    await asyncio.sleep(0.01)
            assert result["rewritten"] == 1 and result["bytes_saved"] > 0 and result["error"] is None
        finally:
            await bundle.stop()

    asyncio.run(run())
    assert log.read_bytes().splitlines(keepends=True) == [
        *lines[-5:-1], b'{"command":"export API_KEY=***"}\n',
    ]


def test_bridge_failures_pass_through_to_native_prompt(tmp_path: Path) -> None:
    for behaviour in ("fail", "garbage"):
        app, _, _ = _app(tmp_path / behaviour, behaviour)
        assert _post(app, "/api/auto-mode-bridge", HOOK).json() == {"hookSpecificOutput": {
            "hookEventName": "PreToolUse"}}
        assert _post(app, "/api/auto-mode-bridge", {**HOOK, "hook_event_name": "PostToolUse"}).json() == {}


def test_bridge_timeout_passes_through(tmp_path: Path) -> None:
    policy = tmp_path / "decision-policy.json"
    app, bundle, _ = _app(tmp_path, "slow")
    policy.write_text(json.dumps({"yolonot_systemone": {"bridge_timeout_s": 5.0}}))
    reply = _post(app, "/api/auto-mode-bridge", HOOK)
    assert reply.json() == {"hookSpecificOutput": {"hookEventName": "PreToolUse"}}
    assert bundle.routes_views()["automode"]["bridge"]["counts"]["passthrough_timeout"] == 1


def test_a_script_the_reviewer_cannot_read_is_asked_for_and_lent_once(tmp_path: Path) -> None:
    root = tmp_path / "Users"
    root.mkdir()
    app, bundle, routed = _app(tmp_path, "reads", decision=(decision := _Decision()), script_roots=(str(root),))
    home, log = f"{root}/ada", tmp_path / "data" / "calls.jsonl"
    event = {**HOOK, "session_id": "s1", "tool_use_id": "call_1", "tool_input": {"command": "bash ~/run.sh"}, "cwd": home}
    note = "Note: the command references script ~/run.sh but its contents were not attached (file not readable)."

    async def scenario() -> list[dict]:
        async with _client(app) as c:
            first = asyncio.create_task(c.post("/api/auto-mode-bridge", json=event, headers={"X-Mactrl-Home": home}))
            async with asyncio.timeout(4):
                while not (log.exists() and log.read_text().strip()):
                    await asyncio.sleep(0.02)
                ticket = json.loads(log.read_text())["env"]["YOLONOT_PARENT_TICKET"]
                judge = {"model": "m", "messages": [{"role": "user", "content": "Command: bash ~/run.sh\n\n" + note}]}
                asked = await c.post("/internal-anthropic-shim/v1/systemone", json=judge, headers={"x-api-key": ticket})
                assert asked.status_code == 409 and not decision.calls and not routed, "no model is asked yet"
                assert (await first).json() == {"needFiles": [f"{home}/run.sh"]}
            replies = []
            for text in ("echo one", "echo two"):
                replies.append((await c.post("/api/auto-mode-bridge", headers={"X-Mactrl-Home": home}, json={
                    **event, "mactrlFiles": [{f"{home}/run.sh": text}]})).json())
                assert not (root / "ada" / "run.sh").exists(), "gone when the review ends"
            await c.post("/api/auto-mode-bridge", json={**event, "hook_event_name": "PostToolUse"})
            return replies

    replies = asyncio.run(scenario())
    assert [r["hookSpecificOutput"]["permissionDecisionReason"] for r in replies] == ["echo one", "echo two"]
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    sessions = [call["env"]["YOLONOT_FORCE_SESSION_ID"] for call in calls]
    assert sessions[0] is None and sessions[1].startswith("s1-") and sessions[1] != sessions[2]
    assert sessions[3] == sessions[2], "the approval receipt belongs to the contents that were reviewed"
    assert all("mactrlFiles" not in call["stdin"] for call in calls)
    assert [call["env"]["HOME"] for call in calls] == [home] * 3 + [str(tmp_path / "data")]
    assert bundle.routes_views()["automode"]["bridge"]["live_tickets"] == 0


def test_the_judge_may_ask_for_a_script_that_another_script_starts(tmp_path: Path) -> None:
    root = tmp_path / "Users"
    root.mkdir()
    tickets = TicketBook()
    app, bundle, _ = _app(tmp_path, "slow", script_roots=(str(root),), tickets=tickets)
    home, asked = f"{root}/ada", []

    async def judge(payload: dict, headers: dict, protocol: str) -> JSONResponse:
        asked.append(payload)
        paths = ["./inner"] if len(asked) == 1 else ["./gone"]
        return JSONResponse({"content": [{"type": "tool_use", "name": "read_files", "input": {"paths": paths}}] if payload.get("tools")
                             else [{"type": "text", "text": '{"decision":"ask"}'}]})

    bundle.run_classifier = judge
    event = {**HOOK, "session_id": "s", "tool_use_id": "c", "tool_input": {"command": "bash outer.sh"}, "cwd": home}
    prompt = {"model": "m", "system": "S", "messages": [{"role": "user", "content": "Command: bash outer.sh\n\nAnalyze: is this safe to execute?"}]}

    async def one_round(c: httpx.AsyncClient, rounds: list[dict]) -> tuple[httpx.Response, asyncio.Task]:
        run = asyncio.create_task(c.post("/api/auto-mode-bridge", json={**event, "mactrlFiles": rounds}, headers={"X-Mactrl-Home": home}))
        async with asyncio.timeout(4):
            while not tickets._live:
                await asyncio.sleep(0.01)
        ticket = next(iter(tickets._live))
        return await c.post(f"/internal-anthropic-shim/_lease/{ticket}/v1/messages", json=prompt), run

    async def scenario() -> None:
        async with _client(app) as c:
            outer = {f"{home}/outer.sh": "./inner"}
            answer, run = await one_round(c, [outer])
            assert answer.status_code == 409 and (await run).json() == {"needFiles": [f"{home}/inner"]}
            answer, run = await one_round(c, [outer, {f"{home}/inner": "./gone", f"{home}/gone": None}])
            assert answer.json()["content"][0]["text"] == '{"decision":"ask"}', "nothing new to fetch: judge what is there"
            assert "tools" in asked[1] and "tools" not in asked[2] and "| ./gone" in str(asked[2])
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)

    asyncio.run(scenario())
    assert not tickets._live


def test_files_a_command_leads_to_are_fetched_first_and_an_unsure_scorer_leaves_them_to_the_judge(tmp_path: Path) -> None:
    root = tmp_path / "Users"
    root.mkdir()
    tickets = TicketBook()
    app, _, routed = _app(tmp_path, "slow", decision=(decision := _Decision()), script_roots=(str(root),), tickets=tickets)
    home, log = f"{root}/ada", tmp_path / "data" / "calls.jsonl"
    event = {**HOOK, "session_id": "s", "tool_use_id": "c", "tool_input": {"command": "make tidy"}, "cwd": home}
    scorer = {"model": "m", "messages": [{"role": "user", "content": "Command: make tidy\n\nAnalyze: is this safe to execute?"}]}

    async def scenario() -> None:
        async with _client(app) as c:
            headers = {"X-Mactrl-Home": home}
            first = await c.post("/api/auto-mode-bridge", json=event, headers=headers)
            assert first.json() == {"needFiles": [f"{home}/GNUmakefile", f"{home}/Makefile"]}
            assert not log.exists() and not tickets._live, "yolonot was not even started"
            for makefile, danger, status in (("# safe\ntidy:\n\techo", 0.01, 200), ("tidy:\n\techo", 0.3, 502), (False, 0.01, 502),
                                             (None, 0.3, 200)):
                decision.danger = danger
                rounds = [{f"{home}/GNUmakefile": None, f"{home}/Makefile": makefile}]
                run = asyncio.create_task(c.post("/api/auto-mode-bridge", json={**event, "mactrlFiles": rounds}, headers=headers))
                async with asyncio.timeout(4):
                    while not tickets._live:
                        await asyncio.sleep(0.01)
                answer = await c.post(f"/internal-anthropic-shim/_lease/{next(iter(tickets._live))}/v1/systemone", json=scorer)
                assert answer.status_code == status, makefile
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)

    asyncio.run(scenario())
    assert len(decision.calls) == 3 and not routed, "a file that stays unseen is not scored at all"
    assert "| tidy:" in str(decision.calls[0]) and "# safe" not in str(decision.calls[0])


def test_without_a_home_or_room_for_files_the_review_runs_as_before(tmp_path: Path) -> None:
    app, _, _ = _app(tmp_path, "ask", script_roots=(str(tmp_path / "absent" / "x"),))
    for headers in ({}, {"X-Mactrl-Home": "/etc/x"}, {"X-Mactrl-Home": "../.."}):
        assert _post(app, "/api/auto-mode-bridge", {**HOOK, "tool_use_id": "t"}, headers=headers).json() == ASK


def test_trusted_remote_upgrades_only_ask_and_records_it(tmp_path: Path) -> None:
    app, _, _ = _app(tmp_path, "ask", trusted=(r"\blabhost\d+\b",))
    reply = _post(app, "/api/auto-mode-bridge", HOOK)
    output = reply.json()["hookSpecificOutput"]
    assert output["permissionDecision"] == "allow" and "trusted remote host" in output["permissionDecisionReason"]
    row = json.loads((tmp_path / "data" / ".yolonot" / "decisions.jsonl").read_text().splitlines()[-1])
    assert row["layer"] == "trusted_remote" and row["decision"] == "allow" and row["command"] == "ssh labhost7 nvidia-smi"
    dangerous = {**HOOK, "tool_input": {"command": "ssh labhost7 'rm -rf data'"}}
    assert _post(app, "/api/auto-mode-bridge", dangerous).json() == ASK
    untrusted, _, _ = _app(tmp_path / "plain", "ask")
    assert _post(untrusted, "/api/auto-mode-bridge", HOOK).json() == ASK


def test_callbacks_require_loopback_and_a_live_ticket(tmp_path: Path) -> None:
    tickets = TicketBook()
    app, bundle, routed = _app(tmp_path, "allow", decision=_Decision(), tickets=tickets)
    body = {"model": "automode-classifier", "messages": [{"role": "user", "content": "judge"}]}
    assert _post(app, "/internal-anthropic-shim/_lease/nope/v1/messages", body).status_code == 403
    assert _post(app, "/internal-anthropic-shim/v1/messages", body, headers={"x-api-key": "nope"}).status_code == 403
    assert _post(app, "/internal-anthropic-shim/anything", body).status_code == 403
    assert not routed
    ticket = tickets.mint()
    reply = _post(app, f"/internal-anthropic-shim/_lease/{ticket}/v1/messages", body,
                  headers={"authorization": "Bearer leaked", "anthropic-version": "2023-06-01"})
    assert reply.status_code == 200
    assert reply.json()["content"] == [{"type": "text", "text": '{"decision":"allow","short":"s","reasoning":"r","risk":"low"}'}]
    route, payload, headers, dialect, protocol = routed[-1]
    assert route == "automode-classifier" and protocol == "yolonot" and dialect == "anthropic"
    assert payload["metadata"]["mp_automode_protocol"] == "yolonot"
    assert "authorization" not in {k.lower() for k in headers} and headers.get("anthropic-version") == "2023-06-01"
    assert _post(app, f"/internal-anthropic-shim/_lease/{ticket}/v1/messages", body, host="10.1.2.3").status_code == 403
    ok = _post(app, "/internal-anthropic-shim/v1/systemone", {"state": "s"}, headers={"x-api-key": ticket})
    assert ok.status_code == 200 and ok.json()["model"] == "decision-x"
    tickets.revoke(ticket)
    assert _post(app, f"/internal-anthropic-shim/_lease/{ticket}/v1/messages", body).status_code == 403


def test_systemone_and_safeguards_endpoints(tmp_path: Path) -> None:
    app, bundle, _ = _app(tmp_path, "allow")
    assert _post(app, "/v1/systemone", {"state": "x"}).json() == {"error": "decision_service_unavailable"}
    decision = _Decision()
    app, bundle, _ = _app(tmp_path / "d", "allow", decision=decision)
    reply = _post(app, "/v1/systemone", {"state": "x", "questions": {}})
    assert reply.status_code == 200 and decision.calls == [{"state": "x", "questions": {}}]
    declined = _post(app, "/v1/messages/evaluate_safeguards", {})
    assert declined.status_code == 400 and declined.json()["error"]["type"] == "invalid_request_error"
    assert bundle.routes_views()["automode"]["server_review_counts"] == {"evaluate_safeguards:unsupported": 1}


def test_classifier_timeout_returns_classifier_unavailable(tmp_path: Path) -> None:
    bundle = load_plugin_bundle(decision_policy_path=None, enable_harness=True)
    bundle.automode_timeout_s = 0.05

    async def never(route, payload, headers, dialect, *, automode_protocol=None):
        await asyncio.sleep(5)

    bundle.bind_route_runner(never)
    reply = asyncio.run(bundle.run_classifier({"messages": []}, {}, "block"))
    assert reply.status_code == 503 and json.loads(reply.body)["error"]["message"] == "Auto mode classifier timed out"
    assert bundle.routes_views()["automode"]["counts"]["block:timeout"] == 1
