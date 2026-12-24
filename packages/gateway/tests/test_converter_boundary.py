"""Antigravity's system-row converter boundary preserves tool exchanges."""
import asyncio
import copy
import json
import unittest

import pytest

from mpgateway.routing import RouteSettings
from wave8_gateway_support import FakeTransport, build, chat_sse, client, error_body, message_events, sse

from mpgateway.shaping import demote_mid_system_for_chat
from mpgateway_harness.agy_compiler import format_system_message


def demote(body):
    return demote_mid_system_for_chat(body, antigravity_format=True)


def text(value):
    return {"type": "text", "text": value}


def reminder(value):
    return text(f"<system-reminder>\n{value}\n</system-reminder>")


def sysmsg(value, *, preamble=False):
    return text(format_system_message(value, include_preamble=preamble))


def message(role, content, **fields):
    return {"role": role, "content": content, **fields}


CALLS = message("assistant", [
    {"type": "tool_use", "id": f"toolu_{i}", "name": "Read", "input": {}} for i in range(2)
])
RESULTS = [
    {"type": "tool_result", "tool_use_id": f"toolu_{i}", "content": str(i)} for i in range(2)
]
CONTROL = message("system", [], output_config={"effort": "high"}, clear_at=1,
                  tool_addition=[{"name": "Added"}], tool_removal=["Removed"])


class MidSystemTests(unittest.TestCase):
    def test_string_multiblock_consecutive_and_already_wrapped(self):
        ready = text("<SYSTEM-REMINDER>already wrapped</SYSTEM-REMINDER>")
        body = {"system": "top-level untouched", "messages": [
            message("user", "start"), message("assistant", "answer"),
            message("system", "first"), message("developer", [text("second"), text("third")]),
            message("system", [ready]), message("user", "continue"),
        ]}
        snapshot = copy.deepcopy(body)
        rewritten, demoted, dropped = demote(body)
        self.assertEqual((demoted, dropped), (3, 0))
        self.assertEqual(rewritten["system"], snapshot["system"])
        self.assertEqual(rewritten["messages"], [*snapshot["messages"][:2], message("user", [
            sysmsg("first", preamble=True), sysmsg("second\nthird"), sysmsg("already wrapped"), text("continue"),
        ])])
        self.assertEqual(body, snapshot)
        self.assertIs(rewritten["messages"][1], body["messages"][1])

    def test_tool_results_stay_paired_and_controls_are_dropped(self):
        body = {"messages": [message("user", "read"), CALLS, message("system", "mid"), CONTROL,
                             message("user", [*RESULTS, text("next")])]}
        original = copy.deepcopy(body)
        rewritten, demoted, dropped = demote(body)
        self.assertEqual((demoted, dropped), (1, 1))
        self.assertEqual(rewritten["messages"], [original["messages"][0], CALLS,
                         message("user", [*RESULTS, sysmsg("mid", preamble=True), text("next")])])
        self.assertEqual(body, original)

    def test_split_tool_results_do_not_emit_user_text_between_chat_tool_messages(self):
        body = {"messages": [message("user", "read"), CALLS, message("system", "first"),
                             message("user", RESULTS[:1]), message("developer", "second"),
                             message("user", [RESULTS[1], text("next")])]}
        out, demoted, dropped = demote(body)
        self.assertEqual((demoted, dropped), (2, 0))
        self.assertEqual(out["messages"], [*body["messages"][:2], body["messages"][3],
                         message("user", [RESULTS[1], sysmsg("first", preamble=True), sysmsg("second"), text("next")])])

    def test_mixed_wrapped_and_plain_blocks_are_not_double_wrapped(self):
        body = {"messages": [message("system", [text("start"), reminder("middle"), text("end")]),
                             message("user", "next")]}
        out, demoted, dropped = demote(body)
        self.assertEqual((demoted, dropped), (1, 0))
        self.assertEqual(
            [block["text"] for block in out["messages"][0]["content"]],
            [block["text"] for block in [sysmsg("start", preamble=True), sysmsg("middle"), sysmsg("end"), text("next")]],
        )

    def test_reminder_before_assistant_and_at_end(self):
        body = {"messages": [message("user", "start"), message("system", "before answer"),
                             message("assistant", "answer"), message("developer", "tail")]}
        out, demoted, dropped = demote(body)
        self.assertEqual((demoted, dropped), (2, 0))
        self.assertEqual(out["messages"], [
            message("user", [text("start"), sysmsg("before answer", preamble=True), sysmsg("tail", preamble=True)]),
            message("assistant", "answer"),
        ])

    def test_no_user_synthesizes_one_and_no_system_is_a_noop(self):
        out, demoted, dropped = demote({"messages": [message("system", "only")]})
        self.assertEqual((demoted, dropped), (1, 0))
        self.assertEqual(out["messages"], [message("user", [sysmsg("only", preamble=True)])])
        body = {"messages": out["messages"]}
        same, demoted, dropped = demote(body)
        self.assertIs(same, body)
        self.assertEqual((demoted, dropped), (0, 0))

    def test_control_blocks_are_not_serialized_as_instructions(self):
        body = {"messages": [CONTROL, message("developer", [text(" "), {"type": "clear_at", "index": 3}])]}
        self.assertEqual(demote(body), ({"messages": []}, 0, 2))




AGY = "antigravity/gemini-fixture"
CLAUDE = "claude/claude-fixture"
CODEX = "codex/gpt-fixture"
PROVIDERS = {AGY: "gemini", "aistudio/gemini-fixture": "gemini", CLAUDE: "anthropic", CODEX: "openai"}
NAMED = {"type": "tool", "name": "Read"}


def route_fixture(tmp_path, upstreams, body, *replies, max_attempts=1):
    routes = {"routes": {"fixture": [{"upstream": model, "provider": PROVIDERS[model]} for model in upstreams]},
              "search": {"route": "fixture"}}
    transport = FakeTransport(*replies)
    app = build(tmp_path, transport, routes=json.dumps(routes), route_settings=RouteSettings(
        agy_fail_closed=False, max_attempts=max_attempts, transient_retries=0))
    snapshot = copy.deepcopy(body)

    async def call():
        async with client(app) as session:
            reply = await session.post("/v1/messages", json={"model": "fixture", "max_tokens": 32, **body})
            route_view = (await session.get("/__routes")).json()
            return reply, route_view

    reply, route_view = asyncio.run(call())
    assert body == snapshot
    return reply, transport.calls, route_view


@pytest.mark.parametrize("choice", [NAMED, {"type": "any"}])
@pytest.mark.parametrize("model", [AGY, "aistudio/gemini-fixture"])
def test_forced_tool_choice_does_not_consume_gemini_attempt(tmp_path, model, choice):
    body = {"messages": [message("user", "question")], "tool_choice": choice,
            "tools": [{"name": "Read", "input_schema": {"type": "object"}}]}
    exhausted, calls, view = route_fixture(tmp_path, [model], body)
    assert exhausted.status_code == 502 and calls == [] and view["cooldowns"] == {}
    assert exhausted.json()["error"]["attempts"][0]["skipped"] == "tool_choice_unsupported"
    ok = (200, sse(message_events(text("fallback"))))
    response, calls, _ = route_fixture(tmp_path, [model, CLAUDE], body, ok)
    assert response.status_code == 200 and len(calls) == 1
    assert calls[0].body["tool_choice"] == choice and calls[0].url.endswith("/messages")


@pytest.mark.parametrize("choice", [None, {"type": "auto"}, {"type": "none"}])
def test_ordinary_tool_choice_uses_chat_converter(tmp_path, choice):
    body = {"messages": [message("user", "question")]}
    if choice:
        body["tool_choice"] = choice
    response, calls, _ = route_fixture(tmp_path, [AGY], body, (200, chat_sse()))
    assert response.status_code == 200 and len(calls) == 1
    assert calls[0].url.endswith("/chat/completions")


def test_forced_search_choice_uses_native_cpa_messages(tmp_path):
    choice = {"type": "tool", "name": "web_search"}
    body = {"messages": [message("user", "question")], "tool_choice": choice,
            "tools": [{"type": "web_search_20250305", "name": "web_search"}]}
    response, calls, _ = route_fixture(tmp_path, [AGY], body, (200, sse(message_events(text("results")))))
    assert response.status_code == 200 and len(calls) == 1
    assert calls[0].url.endswith("/messages") and calls[0].body["tool_choice"] == choice


def test_mid_system_demotion_is_candidate_local_when_failing_over(tmp_path):
    signed_calls = message("assistant", [
        {"type": "tool_use", "id": f"toolu_{i}", "name": "Read", "input": {},
         "extra_content": {"google": {"thought_signature": f"SigFixture_{i}"}}}
        for i in range(2)
    ])
    body = {"messages": [message("user", "start"), signed_calls,
                         message("system", "private reminder body"), CONTROL, message("user", RESULTS)]}
    failing = (503, error_body("api_error", "unavailable"))
    response, calls, view = route_fixture(tmp_path, [AGY, CODEX], body, failing, (200, chat_sse()), max_attempts=2)
    assert response.status_code == 200 and len(calls) == 2
    messages = calls[0].body["messages"]
    roles = [item["role"] for item in messages]
    assert roles.index("tool") + 1 == roles.index("tool", roles.index("tool") + 1)
    assert "<SYSTEM_MESSAGE>\nprivate reminder body\n</SYSTEM_MESSAGE>" in messages[-1]["content"]
    assert all("<SYSTEM_MESSAGE>" not in str(item) for item in calls[1].body["messages"])
    assert view["mid_system"] == {"demoted": 1, "control_only_dropped": 1}
