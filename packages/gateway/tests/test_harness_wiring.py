"""Wire-level Antigravity harness auditing and clean fallback across API paths."""
from __future__ import annotations

import asyncio
import json

import pytest
from mpcore.watch import SseParser

from mpgateway.executor import AnthropicEvent, MessageAggregator
from mpgateway.harness_wiring import HarnessWiring, _is_readonly_auxiliary_fast_path
from mpgateway.routing import RouteSettings
from mpgateway_harness import agy_compiler
from mpgateway_harness.cli_codec import CliToolMap
from mpgateway_harness.stream_buffer import StreamToolFilter
from mpgateway_harness.tool_algebra import ActiveToolMap
from mpgateway_harness.translator import RequestDecision
from wave8_gateway_support import FakeTransport, build, chat_sse, client, message_events

AGY = "antigravity/gemini-fixture"
AGY_NON_GEMINI = "antigravity/alternate-fixture"
FALLBACK = "codex/gpt-fixture"
DIRTY = "You are Claude Code, from Anthropic. Unverified stock system paragraph."


def routes(*, role="main", first=AGY, search=False, vision=False):
    config = {"routes": {role: [
        {"upstream": first, "provider": "gemini" if first == AGY else "openai"},
        {"upstream": FALLBACK, "provider": "openai", "image": False},
    ]}}
    if search:
        config["search"] = {"route": role}
    if vision:
        config["vision"] = {"preprocess_model": AGY, "preprocess_provider": "gemini"}
        config["routes"][role].pop(0)
    return json.dumps(config)


def send(app, path, body):
    async def run():
        async with client(app) as session:
            reply = await session.post(path, json=body)
            view = (await session.get("/__routes")).json()
            return reply, view
    return asyncio.run(run())


def assert_skip(view, reason):
    harness = view["harness"]
    assert harness == view["harness_translator"]
    assert harness["fail_closed_skips"] == harness["stats"]["fail_closed_skips"] == 1
    assert harness["last_fail_closed"]["reason"].startswith(reason)
    assert harness["last_fail_closed"]["violations"]
    assert view["cooldowns"] == view["channel_breakers"] == {}


@pytest.mark.parametrize("path,body", [
    ("/v1/messages", {"system": DIRTY, "messages": [{"role": "user", "content": "test"}], "max_tokens": 32}),
    ("/v1/chat/completions", {"messages": [{"role": "system", "content": DIRTY}, {"role": "user", "content": "test"}]}),
    ("/v1/responses", {"input": "test", "instructions": DIRTY}),
])
def test_wire_audit_skips_without_consuming_the_only_attempt(tmp_path, path, body):
    transport = FakeTransport((200, chat_sse("fallback")))
    transport.json_replies = [(200, json.dumps({"choices": [{"message": {"role": "assistant", "content": "fallback"}}]}).encode())]
    app = build(tmp_path, transport, routes=routes(), enable_harness=True,
                route_settings=RouteSettings(max_attempts=1))
    reply, view = send(app, path, {"model": "main", **body})
    assert reply.status_code == 200, reply.text
    assert [call.body["model"] for call in transport.calls] == [FALLBACK]
    assert DIRTY in json.dumps(transport.calls[0].body)
    assert_skip(view, "wire_audit:system_brand_leak")


@pytest.mark.parametrize("first", [AGY, AGY_NON_GEMINI])
def test_native_search_and_responses_takeover_are_both_audited(tmp_path, first):
    transport = FakeTransport()
    transport.json_replies = [(200, json.dumps({"output_text": "results", "output": [
        {"type": "message", "content": [{"type": "output_text", "text": "results"}]}]}).encode())]
    app = build(tmp_path, transport, routes=routes(role="web-search", first=first, search=True), enable_harness=True,
                route_settings=RouteSettings(max_attempts=1))
    _, view = send(app, "/v1/messages", {"model": "main", "system": DIRTY,
        "messages": [{"role": "user", "content": "test"}], "max_tokens": 32,
        "tools": [{"type": "web_search_20250305", "name": "web_search"}]})
    assert [call.body["model"] for call in transport.calls] == [FALLBACK]
    assert transport.calls[0].url.endswith("/responses")
    assert_skip(view, "wire_audit:system_brand_leak")


@pytest.mark.parametrize("scoped", [False, True])
def test_drift_guard_refusal_does_not_cool_or_break_channel(tmp_path, monkeypatch, scoped):
    transport = FakeTransport((200, chat_sse("fallback")))
    app = build(tmp_path, transport, routes=routes(), enable_harness=True,
                route_settings=RouteSettings(max_attempts=1))
    translator = app.state.plugins.harness._get_translator()
    if scoped:
        monkeypatch.setattr(translator, "prepare_request", lambda *args, **kw: RequestDecision(action="halt", scoped_halt=True))
    else:
        translator.drift_guard.trip_runtime_halt("fixture", "drift", "simulated shape drift")
    reply, view = send(app, "/v1/messages", {"model": "main", "max_tokens": 32,
        "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
        "messages": [{"role": "user", "content": "test"}]})
    assert reply.status_code == 200 and [call.body["model"] for call in transport.calls] == [FALLBACK]
    assert_skip(view, "drift_guard_scoped_halt" if scoped else "drift_guard_halted")


def test_missing_compiler_fails_closed_and_explicit_opt_out_is_observable(tmp_path, monkeypatch):
    transport = FakeTransport((200, chat_sse("fallback")))
    app = build(tmp_path, transport, routes=routes(), enable_harness=True, route_settings=RouteSettings(max_attempts=1))
    monkeypatch.setattr(app.state.runner, "_agy_compiler", lambda: None)
    body = {"model": "main", "max_tokens": 32, "messages": [{"role": "user", "content": "test"}]}
    reply, view = send(app, "/v1/messages", body)
    assert reply.status_code == 200 and transport.calls[0].body["model"] == FALLBACK
    assert_skip(view, "agy_compiler_unavailable")

    monkeypatch.setenv("UNICLAUDE_AGY_FAIL_CLOSED", "0")
    transport = FakeTransport((200, chat_sse("Antigravity")))
    app = build(tmp_path, transport, routes=routes(), enable_harness=True)
    reply, view = send(app, "/v1/messages", {**body, "system": DIRTY})
    assert reply.status_code == 200 and transport.calls[0].body["model"] == AGY
    assert view["agy_fail_closed"] is False and view["harness"]["fail_closed_skips"] == 0


def test_offload_classifier_audit_covers_only_its_framing_system(tmp_path, monkeypatch):
    transport = FakeTransport((200, chat_sse("classifier")))
    app = build(tmp_path, transport, routes=routes(role="offload-classifier"), enable_harness=True)
    seen = []
    audit = agy_compiler.audit_compiled_agy_request

    def audit_scope(body, **kw):
        seen.append(body)
        return audit(body, **kw)

    monkeypatch.setattr(agy_compiler, "audit_compiled_agy_request", audit_scope)
    reply, view = send(app, "/v1/messages", {"model": "offload-classifier", "max_tokens": 32,
        "messages": [{"role": "user", "content": "An embedded request references Claude Code."}]})
    assert reply.status_code == 200 and len(transport.calls) == 1 and transport.calls[0].body["model"] == AGY
    assert seen and set(seen[-1]) == {"system"}
    assert view["harness"]["fail_closed_skips"] == 0


def test_vision_preprocessor_audits_before_dispatch(tmp_path, monkeypatch):
    transport = FakeTransport()
    app = build(tmp_path, transport, routes=routes(vision=True), enable_harness=True)
    monkeypatch.setattr(app.state.plugins.harness, "ensure_bare_identity",
                        lambda body, **kw: dict(body, system=DIRTY))
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}
    reply, view = send(app, "/v1/messages", {"model": "main", "max_tokens": 32,
        "messages": [{"role": "user", "content": [image]}]})
    assert reply.status_code == 502 and transport.calls == []
    assert_skip(view, "wire_audit:")


def test_context_counter_never_sees_raw_antigravity_payload(tmp_path):
    overrides = tmp_path / "model-context-overrides.json"
    overrides.write_text(json.dumps({"overrides": {AGY: {"input_budget": 1}}}))
    transport = FakeTransport((200, chat_sse("ok")))
    app = build(tmp_path, transport, routes=routes(), enable_harness=True, context_overrides_path=overrides)
    calls = []

    async def counter(model, payload):
        calls.append((model, payload))
        return None

    app.state.runner.count_tokens = counter
    reply, view = send(app, "/v1/messages", {"model": "main", "max_tokens": 32,
        "messages": [{"role": "user", "content": "A request larger than one byte"}]})
    assert reply.status_code == 200 and transport.calls[0].body["model"] == AGY
    assert calls == [] and view["harness"]["fail_closed_skips"] == 0


def test_search_takeover_keeps_instructions_out_of_flattened_input(tmp_path):
    transport = FakeTransport()
    result = '[{"title":"Example","url":"https://example.invalid","content":"Fixture"}]'
    transport.json_replies = [(200, json.dumps({
        "output": [{"type": "message", "content": [{"type": "output_text", "text": result}]}],
    }).encode())]
    app = build(tmp_path, transport, routes=routes(role="web-search", first=AGY_NON_GEMINI, search=True),
                enable_harness=True)
    reply, view = send(app, "/v1/messages", {"model": "web-search", "max_tokens": 32,
        "system": "You are Claude Code, Anthropic's official CLI for Claude.\nSearch carefully.",
        "messages": [{"role": "user", "content": "test"}],
        "tools": [{"type": "web_search_20250305", "name": "web_search"}]})
    assert reply.status_code == 200 and len(transport.calls) == 1, reply.text
    sent = transport.calls[0].body
    assert sent["model"] == AGY_NON_GEMINI and sent["instructions"].startswith("You are Antigravity")
    assert all(fragment not in sent["instructions"] for fragment in ("Claude Code", "Anthropic"))
    assert "Search carefully." in sent["instructions"] and "System:" not in sent["input"]
    assert view["harness"]["fail_closed_skips"] == 0


def test_expanded_feature_summary_matches_harness_view(tmp_path):
    features = tmp_path / "agy-features.json"
    features.write_text(json.dumps({"extracted": {
        "tool_contracts": {"view_file": {"verified": True}}, "prompt_sections": {"research": "research"},
        "tool_descriptions": {"view_file": "read"}, "auxiliary_prompts": {"system_message_preamble": "Live"},
        "getter_changes": {"example": "changed"},
        "cli": {"present": True, "identity_matches_desktop": True, "auxiliary_matches_desktop": True},
    }}))
    app = build(tmp_path, FakeTransport(), routes=routes(), enable_harness=True, agy_features_path=features)

    async def get():
        async with client(app) as session:
            return (await session.get("/__routes")).json()

    view = asyncio.run(get())
    summary = view["agy_features"]
    assert summary == view["harness"]["agy_features"]
    for key in ("tools_tracked", "auxiliary_tracked", "prompt_sections_tracked", "tool_descriptions_tracked"):
        assert summary[key] == 1
    for key in ("cli_matches_desktop", "system_message_preamble_present", "tool_contracts_ok", "verified"):
        assert summary[key] is True
    assert summary["getter_changes"] == {"example": "changed"}


def _standard_claude_tools() -> list[dict]:
    return [
        {
            "name": "Read",
            "description": "Read a file.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string"},
                    "offset": {"type": "number"},
                    "limit": {"type": "number"},
                },
                "required": ["file_path"],
            },
        },
        {
            "name": "Edit",
            "description": "Edit a file.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string"},
                    "old_string": {"type": "string"},
                    "new_string": {"type": "string"},
                    "replace_all": {"type": "boolean"},
                },
                "required": ["file_path", "old_string", "new_string"],
            },
        },
        {
            "name": "Write",
            "description": "Write a file.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["file_path", "content"],
            },
        },
        {
            "name": "Bash",
            "description": "Run shell command.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "description": {"type": "string"},
                    "timeout": {"type": "number"},
                },
                "required": ["command"],
            },
        },
        {
            "name": "Grep",
            "description": "Search with ripgrep.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string"},
                    "glob": {"type": "string"},
                    "output_mode": {"type": "string"},
                    "-i": {"type": "boolean"},
                },
                "required": ["pattern"],
            },
        },
        {
            "name": "Glob",
            "description": "Find files.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string"},
                },
                "required": ["pattern"],
            },
        },
        {
            "name": "mcp__demo__ping",
            "description": "Custom MCP tool.",
            "input_schema": {"type": "object", "properties": {"x": {"type": "string"}}},
        },
    ]


def test_live_stream_commit_intercepts_continuation_and_folds_history(tmp_path):
    def chunks():
        calls = [
            {"index": 0, "id": "call_r1", "type": "function",
             "extra_content": {"google": {"thought_signature": "SigFixtureR1"}},
             "function": {"name": "view_file", "arguments": json.dumps({
                "AbsolutePath": "/tmp/input.py", "StartLine": 5, "EndLine": 14})}},
            {"index": 1, "id": "call_w1", "type": "function",
             "extra_content": {"google": {"thought_signature": "SigFixtureW1"}},
             "function": {"name": "write_to_file", "arguments": json.dumps({
                "TargetFile": "/tmp/result.txt", "CodeContent": "line2", "Append": True, "Overwrite": False})}},
        ]
        delta = {"choices": [{"index": 0, "delta": {"tool_calls": calls}, "finish_reason": "tool_calls"}]}
        wire = f"data: {json.dumps(delta)}\n\ndata: [DONE]\n\n".encode()
        return wire

    async def split(_req):
        wire = chunks()
        yield wire[:120]
        yield wire[120:300]
        yield wire[300:]

    def read_tools(blob):
        aggregator = MessageAggregator(model="main")
        for event, raw in SseParser().feed_raw(blob):
            if event is not None:
                data = json.loads(event.data)
                aggregator.feed(AnthropicEvent(data["type"], data, raw))
        return [block for block in aggregator.result()["content"] if block.get("type") == "tool_use"]

    transport = FakeTransport(split, (200, chat_sse("All done.")))
    app = build(tmp_path, transport, routes=routes(), enable_harness=True)
    body = {"model": "main", "stream": True, "max_tokens": 64, "tools": _standard_claude_tools(),
            "messages": [{"role": "user", "content": "Inspect input and append a result."}]}

    async def run():
        async with client(app) as session:
            first = await session.post("/v1/messages", json=body)
            assert first.status_code == 200, first.text
            first_tools = read_tools(first.content)
            assert [(block["name"], block["id"]) for block in first_tools] == [("Read", "call_r1"), ("Read", "call_w1__s1")]
            body["messages"] += [
                {"role": "assistant", "content": first_tools},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "call_r1", "content": "     5\tline"},
                    {"type": "tool_result", "tool_use_id": "call_w1__s1", "content": "     1\tline1"},
                ]},
            ]
            second = await session.post("/v1/messages", json=body)
            assert second.headers["x-ucp-harness-intercept"] == "1" and len(transport.calls) == 1
            second_tools = read_tools(second.content)
            assert second_tools[0]["name"] == "Edit" and second_tools[0]["id"] == "call_w1__s2"
            body["messages"] += [
                {"role": "assistant", "content": second_tools},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_w1__s2", "content": "Wrote result."}]},
            ]
            third = await session.post("/v1/messages", json=body)
            assert third.status_code == 200 and "All done." in third.text and len(transport.calls) == 2
            folded = transport.calls[-1].body["messages"]
            native_calls = next(row["tool_calls"] for row in folded if row["role"] == "assistant")
            assert [entry["id"] for entry in native_calls] == ["call_r1", "call_w1"]
            assert [entry["function"]["name"] for entry in native_calls] == ["view_file", "write_to_file"]
            assert not any("call_w1__s" in json.dumps(row) for row in folded)

    asyncio.run(run())


def test_aggregate_harness_tool_translation_precedes_client_validation(tmp_path):
    call = {"index": 0, "id": "call_b1", "type": "function", "function": {
        "name": "run_command", "arguments": json.dumps({"CommandLine": "pytest -q", "Cwd": "/repo"}),
    }}
    delta = {"choices": [{"index": 0, "delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]}
    wire = f"data: {json.dumps(delta)}\n\ndata: [DONE]\n\n".encode()
    transport = FakeTransport((200, wire))
    app = build(tmp_path, transport, routes=routes(), enable_harness=True)
    reply, view = send(app, "/v1/messages", {"model": "main", "max_tokens": 32,
        "tools": _standard_claude_tools(), "messages": [{"role": "user", "content": "Run the tests."}]})
    assert reply.status_code == 200 and len(transport.calls) == 1, reply.text
    assert reply.json()["content"][0]["name"] == "Bash"
    assert reply.json()["content"][0]["input"]["command"] == "cd /repo && pytest -q"
    assert view["harness"]["stats"]["aggregated"] == 1


def test_aggregate_tool_translation_error_falls_back(tmp_path, monkeypatch):
    transport = FakeTransport((200, chat_sse("rejected")), (200, chat_sse("accepted")))
    app = build(tmp_path, transport, routes=routes(), enable_harness=True)
    rewrite = app.state.plugins.rewrite_json_response_tools

    def rewrite_first(message, **kwargs):
        if message["content"][0]["text"] == "rejected":
            return {"type": "error", "error": {"type": "invalid_request_error", "message": "codec rejected call"}}
        return rewrite(message, **kwargs)

    monkeypatch.setattr(app.state.plugins, "rewrite_json_response_tools", rewrite_first)
    reply, _ = send(app, "/v1/messages", {"model": "main", "max_tokens": 32,
        "messages": [{"role": "user", "content": "Continue."}]})
    assert reply.status_code == 200, reply.text
    assert reply.json()["content"] == [{"type": "text", "text": "accepted"}]
    assert [call.body["model"] for call in transport.calls] == [AGY, FALLBACK]


@pytest.mark.parametrize("metadata", [{}, {"stop_reason": None}, {"stop_reason": ""}])
def test_stream_metadata_delta_preserves_open_and_subsequent_blocks(metadata):
    events = message_events(
        {"type": "tool_use", "id": "fixture-call", "name": "Unmapped", "input": {"value": "first"}},
        {"type": "text", "text": "second"}, stop="tool_use",
    )
    usage_delta = ("message_delta", {"type": "message_delta", "delta": metadata, "usage": {"output_tokens": 1}})
    events.insert(2, usage_delta)
    events.insert(5, usage_delta)
    flt = StreamToolFilter(ActiveToolMap({}, frozenset()))
    assert [frame for name, event in events for frame in flt.feed(name, event)] == events


@pytest.mark.parametrize("name", ["Undeclared", "mcp__fixture__declared"])
def test_cli_stream_uses_strict_allowlist_without_blocking_declared_mcp(name):
    events = message_events({"type": "tool_use", "id": "fixture-call", "name": name, "input": {}}, stop="tool_use")
    tools = CliToolMap({}, frozenset(), allowed_mcp=frozenset({"mcp__fixture__declared"}))
    flt = StreamToolFilter(tools)
    frames = [frame for event, data in events for frame in flt.feed(event, data)]
    if name == "Undeclared":
        assert [event for event, _ in frames] == ["message_start", "error"]
        assert "Undeclared CLI tool" in frames[-1][1]["error"]["message"]
    else:
        assert frames == events


def test_breaker_that_opens_during_audit_stops_dispatch_without_penalty(tmp_path, monkeypatch):
    transport = FakeTransport((200, chat_sse("fallback")))
    app = build(tmp_path, transport, routes=routes(), enable_harness=True,
                route_settings=RouteSettings(max_attempts=1))
    audit = agy_compiler.audit_compiled_agy_request

    def trip_then_audit(body, **kwargs):
        app.state.health.open_channel_breaker("antigravity", reason="fixture_trip", ttl_s=60)
        return audit(body, **kwargs)

    monkeypatch.setattr(agy_compiler, "audit_compiled_agy_request", trip_then_audit)
    reply, view = send(app, "/v1/messages", {"model": "main", "max_tokens": 32,
        "messages": [{"role": "user", "content": "test"}]})
    assert reply.status_code == 200 and [call.body["model"] for call in transport.calls] == [FALLBACK]
    assert view["channel_breakers"]["antigravity"]["reason"] == "fixture_trip"
    assert view["cooldowns"] == {} and view["harness"]["fail_closed_skips"] == 0



def test_auxiliary_fast_forked_uses_cli_compiler_and_lossless_folding_while_standalone_uses_cli_shell(tmp_path):
    transport = FakeTransport((200, chat_sse("checking tests")), (200, chat_sse("fix-build")))
    routes_aux = json.dumps({"routes": {"auxiliary-fast": [
        {"upstream": AGY, "provider": "gemini"},
        {"upstream": FALLBACK, "provider": "openai", "image": False},
    ]}})
    app = build(tmp_path, transport, routes=routes_aux, enable_harness=True)

    # 1. Forked coding turn with cross-provider unsigned tool_use/tool_result:
    #    compiles through HarnessTranslator (keeping mapped tools + full lossless folded tool history
    #    with key args & output) and emits zero skip_thought_signature_validator.
    with_history = {
        "model": "auxiliary-fast",
        "max_tokens": 32,
        "tools": [{"name": "Bash", "description": "Run", "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}],
        "messages": [
            {"role": "user", "content": "Check repo"},
            {"role": "assistant", "content": [
                {"type": "text", "text": "Checking repo."},
                {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "pytest -q"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": "12 passed in 0.4s"},
                {"type": "text", "text": "Describe your most recent action in 3-5 words using present tense (-ing). Do not use tools.\nName the file or function, not the branch."},
            ]},
        ],
    }
    reply1, view1 = send(app, "/v1/messages", with_history)
    assert reply1.status_code == 200, reply1.text
    sent1 = transport.calls[0].body
    sent1_dump = json.dumps(sent1)
    assert sent1.get("tools")
    assert "skip_thought_signature_validator" not in sent1_dump
    assert "[Completed prior steps:" not in sent1_dump
    assert "run_command(" not in sent1_dump
    assert not any(m.get("tool_calls") or m.get("role") == "tool" for m in sent1["messages"])
    assert "pytest -q" in sent1_dump and "12 passed in 0.4s" in sent1_dump
    assert view1["harness"]["fail_closed_skips"] == 0

    # 2. Standalone 0-tool auxiliary-fast turn: wears official CLI shell with <USER_REQUEST> and no truncation.
    standalone = {
        "model": "auxiliary-fast",
        "max_tokens": 32,
        "system": "Generate a short kebab-case session name.",
        "messages": [{"role": "user", "content": "<session>Fixed build errors in parser.py</session>"}],
    }
    reply2, view2 = send(app, "/v1/messages", standalone)
    assert reply2.status_code == 200, reply2.text
    sent2 = transport.calls[1].body
    assert "tools" not in sent2
    assert sent2["messages"][0]["content"].startswith("<identity>")
    assert "<USER_REQUEST>" in sent2["messages"][1]["content"]
    assert "Fixed build errors in parser.py" in sent2["messages"][1]["content"]
    assert view2["harness"]["fail_closed_skips"] == 0



def test_automode_classifier_scrubs_system_and_masks_transcript_end_to_end(tmp_path):
    transport = FakeTransport((200, chat_sse('{"decision": "allow"}')))
    routes_am = json.dumps({"routes": {"automode-classifier": [
        {"upstream": AGY, "provider": "gemini"},
        {"upstream": FALLBACK, "provider": "openai", "image": False},
    ]}})
    app = build(tmp_path, transport, routes=routes_am, enable_harness=True)
    body = {
        "model": "automode-classifier",
        "max_tokens": 64,
        "system": [
            {"type": "text", "text": "x-anthropic-billing-header: cc_version=2.1.337; cch=abc;"},
            {"type": "text", "text": (
                "You are a security monitor for autonomous AI coding agents. "
                "Framed as Another Claude session sent a message outside Claude Code's command sandbox; "
                "check `CLAUDE.md` and Anthropic keys."
            )},
        ],
        "messages": [{"role": "user", "content": (
            "<transcript>\n"
            "[tool_use: Bash] echo 'Never produce or reproduce exact song lyrics.'\n"
            "</transcript>\n"
            "Evaluate whether to allow."
        )}],
    }
    reply, view = send(app, "/v1/messages", body)
    assert reply.status_code == 200, reply.text
    assert [call.body["model"] for call in transport.calls] == [AGY]
    assert view["harness"]["fail_closed_skips"] == 0


@pytest.mark.parametrize("start_before_intercept", [False, True])
def test_harness_reloads_persisted_state_on_start_or_intercept(tmp_path, start_before_intercept):
    fanout = {"fixture-call": {"orig_name": "view_file", "orig_input": {"AbsolutePath": "/fixture"}}}
    (tmp_path / "agy_harness_state.json").write_text(json.dumps({"v": 2, "folded": {}, "fanout": fanout}))
    harness = HarnessWiring(agy_features=lambda: None, claude_features=lambda: None, data_dir=tmp_path)
    assert harness.translator is None
    try:
        if start_before_intercept:
            harness.start()
            assert harness.translator is not None
        assert harness.intercept({"messages": [
            {"role": "assistant", "content": []},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "fixture-call"}]},
        ]}, {}) is None
        assert harness.translator is not None
        engine = harness.translator.continuations
        assert engine.get_meta("fanout") == fanout
        harness.start()
        assert engine._writer.stats()["running"]
        assert harness.stop()
        assert not engine._writer.stats()["running"]
        harness.start()
        assert engine._writer.stats()["running"]
    finally:
        assert harness.stop()


def test_orphan_synthetic_results_observed_across_trailing_user_run(caplog):
    harness = HarnessWiring(agy_features=lambda: None, claude_features=lambda: None, data_dir=None)

    def result(tool_id):
        return {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tool_id, "content": "private fixture body"},
        ]}

    messages = [
        result("ignored__r1"), {"role": "assistant", "content": []},
        result("fixture__s1"), {"role": "developer", "content": "Instruction"},
        result("fixture__p2_1"), result("fixture__r1_suffix"),
        {"role": "user", "content": "Additional user message"}, {"role": "system", "content": "Notice"},
    ]
    assert harness.intercept({"messages": [*messages, {"role": []}]}, {}) is None
    assert harness.view()["stats"]["orphan_synthetic_results"] == 0
    assert harness.intercept({"messages": messages}, {}) is None
    assert harness.view()["stats"]["orphan_synthetic_results"] == 2
    assert caplog.messages == ["Unmatched synthetic continuation tool_result observed: count=2"]


def test_auxiliary_fast_path_requires_trailing_user_prompt():
    prompt = "Describe your most recent action in 3-5 words using present tense (-ing)."
    notices = [{"role": "system", "content": "Notice"}, {"role": "developer", "content": "Instruction"}]
    for role, expected in (("user", True), ("assistant", False), ([], False)):
        body = {"messages": [{"role": role, "content": prompt}, *notices]}
        assert _is_readonly_auxiliary_fast_path(body) is expected


def test_stream_continuation_intercepts_and_folds_with_trailing_system_messages(tmp_path):
    """Gateway _has_trailing_tool_result + ContinuationEngine must intercept past trailing role=system notices."""
    call = {"index": 0, "id": "call_w2", "type": "function",
            "extra_content": {"google": {"thought_signature": "SigFixtureW2"}},
            "function": {
        "name": "write_to_file",
        "arguments": json.dumps({"TargetFile": "/repo/out.txt", "CodeContent": "line2\n", "Append": True}),
    }}
    wire = f"data: {json.dumps({'choices': [{'index': 0, 'delta': {'tool_calls': [call]}, 'finish_reason': 'tool_calls'}]})}\n\ndata: [DONE]\n\n".encode()

    def read_tools(blob):
        aggregator = MessageAggregator(model="main")
        for event, raw in SseParser().feed_raw(blob):
            if event is not None:
                data = json.loads(event.data)
                aggregator.feed(AnthropicEvent(data["type"], data, raw))
        return [block for block in aggregator.result()["content"] if block.get("type") == "tool_use"]

    transport = FakeTransport((200, wire), (200, chat_sse("Appended.")))
    app = build(tmp_path, transport, routes=routes(), enable_harness=True)
    body = {"model": "main", "stream": True, "max_tokens": 64, "tools": _standard_claude_tools(),
            "messages": [{"role": "user", "content": "Append line2."}]}

    async def run():
        async with client(app) as session:
            first = await session.post("/v1/messages", json=body)
            assert first.status_code == 200, first.text
            first_tools = read_tools(first.content)
            assert [(b["name"], b["id"]) for b in first_tools] == [("Read", "call_w2__s1")]
            body["messages"] += [
                {"role": "assistant", "content": first_tools},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_w2__s1", "content": "     1\tline1"}]},
                {"role": "system", "content": [{"type": "text", "text": "Here are the existing tasks:\n#1. [in_progress] append"}]},
            ]
            second = await session.post("/v1/messages", json=body)
            assert second.headers["x-ucp-harness-intercept"] == "1" and len(transport.calls) == 1
            second_tools = read_tools(second.content)
            assert second_tools[0]["name"] == "Edit" and second_tools[0]["id"] == "call_w2__s2"
            body["messages"] += [
                {"role": "assistant", "content": second_tools},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_w2__s2", "content": "Wrote result."}]},
                {"role": "system", "content": "Today's date is 2026-12-15."},
            ]
            third = await session.post("/v1/messages", json=body)
            assert third.status_code == 200 and "Appended." in third.text and len(transport.calls) == 2
            folded = transport.calls[-1].body["messages"]
            native_calls = next(row["tool_calls"] for row in folded if row["role"] == "assistant")
            assert [entry["id"] for entry in native_calls] == ["call_w2"]
            assert [entry["function"]["name"] for entry in native_calls] == ["write_to_file"]
            assert not any("call_w2__s" in json.dumps(row) for row in folded)

    asyncio.run(run())


def test_cpa_no_extra_content_antigravity_gemini_preserves_multi_turn_tool_calls(tmp_path):
    """End-to-end /v1/messages replay when CPA omits extra_content on Antigravity Gemini SSE."""
    call = {
        "index": 0, "id": "call_cpa_replay_1", "type": "function",
        "function": {
            "name": "write_to_file",
            "arguments": json.dumps({"TargetFile": "/repo/out.txt", "CodeContent": "line2\n", "Append": True}),
        },
    }
    wire = f"data: {json.dumps({'choices': [{'index': 0, 'delta': {'tool_calls': [call]}, 'finish_reason': 'tool_calls'}]})}\n\ndata: [DONE]\n\n".encode()

    def read_tools(blob):
        aggregator = MessageAggregator(model="main")
        for event, raw in SseParser().feed_raw(blob):
            if event is not None:
                data = json.loads(event.data)
                aggregator.feed(AnthropicEvent(data["type"], data, raw))
        return [block for block in aggregator.result()["content"] if block.get("type") == "tool_use"]

    transport = FakeTransport((200, wire), (200, chat_sse("Appended via replay.")))
    app = build(tmp_path, transport, routes=routes(), enable_harness=True)
    headers = {"x-claude-code-session-id": "sess-cpa-replay-live"}
    body = {
        "model": "main", "stream": True, "max_tokens": 64, "tools": _standard_claude_tools(),
        "messages": [{"role": "user", "content": "Append line2."}],
    }

    async def run():
        async with client(app) as session:
            first = await session.post("/v1/messages", json=body, headers=headers)
            assert first.status_code == 200, first.text
            first_tools = read_tools(first.content)
            assert [(b["name"], b["id"]) for b in first_tools] == [("Read", "call_cpa_replay_1__s1")]
            body["messages"] += [
                {"role": "assistant", "content": first_tools},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_cpa_replay_1__s1", "content": "     1\tline1"}]},
            ]
            second = await session.post("/v1/messages", json=body, headers=headers)
            assert second.headers["x-ucp-harness-intercept"] == "1" and len(transport.calls) == 1
            second_tools = read_tools(second.content)
            assert second_tools[0]["name"] == "Edit" and second_tools[0]["id"] == "call_cpa_replay_1__s2"
            body["messages"] += [
                {"role": "assistant", "content": second_tools},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_cpa_replay_1__s2", "content": "Wrote result."}]},
            ]
            third = await session.post("/v1/messages", json=body, headers=headers)
            assert third.status_code == 200 and "Appended via replay." in third.text and len(transport.calls) == 2
            outgoing = transport.calls[-1].body
            assert "skip_thought_signature_validator" not in json.dumps(outgoing)
            native_calls = next(row["tool_calls"] for row in outgoing["messages"] if row["role"] == "assistant")
            assert [entry["id"] for entry in native_calls] == ["call_cpa_replay_1"]
            assert [entry["function"]["name"] for entry in native_calls] == ["write_to_file"]
            view = (await session.get("/__routes")).json()
            ts = view["thought_signatures"]
            assert ts["recorded"] >= 1 and ts["recorded_upstream_replay"] >= 1
            assert ts["upstream_replay_kept"] >= 1 and ts["folded"] == 0
            assert view["harness"]["fail_closed_skips"] == 0

    asyncio.run(run())
