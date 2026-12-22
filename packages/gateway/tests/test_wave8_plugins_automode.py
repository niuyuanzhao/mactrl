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
log = os.path.join(os.environ["HOME"], "calls.jsonl")
with open(log, "a") as fh:
    fh.write(json.dumps({{"env": {{k: os.environ.get(k) for k in ("LLM_URL", "LLM_MODEL", "LLM_TIMEOUT",
                                                                 "YOLONOT_PARENT_TICKET", "YOLONOT_DIR", "HOME")}},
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
""")
    script.chmod(0o700)
    return str(script)


class _Decision:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.calls: list[Any] = []

    async def systemone(self, body: Any, policy: Any) -> tuple[int, dict]:
        self.calls.append(body)
        return 200, {"answers": {"risk": {"choice": "low"}}, "model": policy["model"]}

    async def native_block(self, body: Any, policy: Any) -> None:
        return None


def _app(tmp_path: Path, behaviour: str, *, decision: Any = None, trusted: tuple[str, ...] = (),
         tickets: TicketBook | None = None, log_max_bytes: int | None = None,
         log_keep_lines: int | None = None) -> tuple[Any, Any, list]:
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
                                   tickets=tickets, log_max_bytes=log_max_bytes, log_keep_lines=log_keep_lines)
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
