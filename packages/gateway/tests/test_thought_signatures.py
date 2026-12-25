"""Persistent signatures and real Chat conversion boundaries using isolated upstreams."""
from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path

import pytest

from mpgateway import thought_signatures as TS
from mpgateway.config import CandidateSpec
from mpgateway.executor import GatewayExecutor, UpstreamResponse
from mpgateway.providers import build_default_provider_registry
from mpgateway.shaping import legal_tool_id
from wave8_gateway_support import FakeTransport, build, client


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class ThoughtSignatureStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ts-store-")
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "thought_signatures.json"
        self.clock = FakeClock()

    def test_record_get_prefix_normalization_and_sentinel_rejection(self):
        store = TS.ThoughtSignatureStore(self.path, clock=self.clock)

        # Reject empty, whitespace, non-string, and sentinel signatures
        for bad_id, bad_sig in (
            ("", "real_sig_1"),
            ("   ", "real_sig_1"),
            (None, "real_sig_1"),
            ("call_1", ""),
            ("call_1", "   \n\t "),
            ("call_1", None),
            ("call_1", "skip_thought_signature_validator"),
            ("call_1", "  SKIP_THOUGHT_SIGNATURE_VALIDATOR  "),
        ):
            self.assertFalse(store.record(bad_id, bad_sig))
        self.assertEqual(store.status()["entries"], 0)
        self.assertEqual(store.status()["recorded"], 0)

        # Cross-prefix matching: call_abc <-> toolu_abc <-> fc_abc <-> abc
        self.assertTrue(store.record("  call_abc123  ", "  CiQRealSignatureBase64==  "))
        self.assertEqual(store.get("call_abc123"), "CiQRealSignatureBase64==")
        self.assertEqual(store.get("toolu_abc123"), "CiQRealSignatureBase64==")
        self.assertEqual(store.get("fc_abc123"), "CiQRealSignatureBase64==")
        self.assertEqual(store.get("abc123"), "CiQRealSignatureBase64==")
        self.assertIsNone(store.get("toolu_missing"))

        # Status exposes counts ONLY — never signature strings or call IDs!
        st = store.status()
        self.assertEqual(st["entries"], 1)
        self.assertEqual(st["recorded"], 1)
        self.assertEqual(st["injected"], 4)
        self.assertEqual(st["misses"], 1)
        blob = json.dumps(st)
        self.assertNotIn("CiQRealSignatureBase64", blob)
        self.assertNotIn("abc123", blob)

    def test_restart_persistence_ttl_pruning_and_max_entries_eviction(self):
        store1 = TS.ThoughtSignatureStore(self.path, max_entries=3, ttl_seconds=60.0, clock=self.clock)
        self.assertTrue(store1.record("call_1", "SIG_1"))
        self.clock.advance(5.0)
        self.assertTrue(store1.record("toolu_2", "SIG_2"))
        self.clock.advance(5.0)
        self.assertTrue(store1.record("fc_3", "SIG_3"))
        self.clock.advance(5.0)
        self.assertTrue(store1.record("call_4", "SIG_4"))

        # Max entries = 3 -> oldest (call_1) evicted
        self.assertEqual(store1.status()["entries"], 3)
        self.assertIsNone(store1.get("call_1"))
        self.assertEqual(store1.get("call_2"), "SIG_2")

        # Restart into a brand-new Store reading the same file
        store2 = TS.ThoughtSignatureStore(self.path, max_entries=3, ttl_seconds=60.0, clock=self.clock)
        self.assertEqual(store2.get("toolu_3"), "SIG_3")
        self.assertEqual(store2.get("fc_4"), "SIG_4")
        self.assertEqual(store2.status()["entries"], 3)

        # Advance past TTL for toolu_2 (recorded at t+5, now t+15 -> +51 => t+66, age 61s > 60s)
        self.clock.advance(51.0)
        self.assertIsNone(store2.get("call_2"))
        self.assertEqual(store2.get("call_3"), "SIG_3")
        self.assertEqual(store2.status()["entries"], 2)

        # Advance past TTL for remaining entries
        self.clock.advance(20.0)
        self.assertIsNone(store2.get("call_4"))
        self.assertEqual(store2.status()["entries"], 0)

    def test_background_writer_lifecycle_and_thread_safety(self):
        store = TS.ThoughtSignatureStore(self.path, clock=self.clock)
        self.assertTrue(store.start_background())
        try:
            errors: list[Exception] = []

            def worker(idx: int):
                try:
                    for j in range(25):
                        cid = f"call_t{idx}_{j}"
                        sig = f"SIG_{idx}_{j}"
                        store.record(cid, sig)
                        got = store.get(f"toolu_t{idx}_{j}")
                        assert got == sig, (got, sig)
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)
            self.assertEqual(errors, [])
            self.assertTrue(store.flush(timeout=5.0))
            ps = store.persistence_status()
            self.assertTrue(ps["running"])
            self.assertIsNone(ps["error"])
            self.assertFalse(ps["pending"])
        finally:
            self.assertTrue(store.stop_background(timeout=5.0))

        self.assertFalse(store.persistence_status()["running"])
        reloaded = TS.ThoughtSignatureStore(self.path, clock=self.clock)
        self.assertEqual(reloaded.status()["entries"], 100)
        self.assertEqual(reloaded.get("fc_t2_17"), "SIG_2_17")


class ToolIdNormalizationTests(unittest.TestCase):
    def test_normalize_antigravity_chat_tool_ids_collision_safe_and_image_anchors(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TS.ThoughtSignatureStore(Path(tmp) / "ts.json")
            store.record("call_abc", "SIG_EXISTING_CALL")
            store.record("toolu_abc", "SIG_COLLIDING_TOOLU")
            store.record("toolu_img_1", "SIG_IMG_1")

            body = {
                "model": "antigravity/gemini-4-neon-xhigh",
                "messages": [
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {"id": "call_abc", "type": "function", "function": {"name": "view_file", "arguments": "{}"}},
                            {"id": "toolu_abc", "type": "function", "function": {"name": "grep_search", "arguments": "{}"}},
                            {"id": "toolu_img_1", "type": "function", "function": {"name": "view_file", "arguments": "{}"}},
                        ],
                    },
                    {"role": "tool", "tool_call_id": "call_abc", "content": "ok1"},
                    {"role": "tool", "tool_call_id": "toolu_abc", "content": "ok2"},
                    {"role": "tool", "tool_call_id": "toolu_img_1", "content": "[image toolu_img_1#1] (shown after the tool results)"},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "[image toolu_img_1#1]"},
                            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                        ],
                    },
                ],
            }
            injected = TS.inject_chat_request(body, "antigravity/gemini-4-neon-xhigh", store=store)
            self.assertEqual(injected, 3)

            tcs = body["messages"][0]["tool_calls"]
            # Existing call_abc preserved; colliding toolu_abc disambiguated to call_abc_1; toolu_img_1 -> call_img_1
            self.assertEqual([tc["id"] for tc in tcs], ["call_abc", "call_abc_1", "call_img_1"])
            self.assertEqual(body["messages"][1]["tool_call_id"], "call_abc")
            self.assertEqual(body["messages"][2]["tool_call_id"], "call_abc_1")
            self.assertEqual(body["messages"][3]["tool_call_id"], "call_img_1")
            # Image carry anchors updated in lockstep in both role=="tool" and role=="user"!
            self.assertEqual(body["messages"][3]["content"], "[image call_img_1#1] (shown after the tool results)")
            self.assertEqual(body["messages"][4]["content"][0]["text"], "[image call_img_1#1]")
            # Thought signatures intact on all 3!
            self.assertEqual(tcs[0]["extra_content"]["google"]["thought_signature"], "SIG_EXISTING_CALL")
            self.assertEqual(tcs[1]["extra_content"]["google"]["thought_signature"], "SIG_COLLIDING_TOOLU")
            self.assertEqual(tcs[2]["extra_content"]["google"]["thought_signature"], "SIG_IMG_1")


def calls(call):
    return {"choices": [{"index": 0, "delta": {"tool_calls": [call]}}]}


def sse_data(data):
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


@pytest.mark.parametrize("json_reply", [False, True])
@pytest.mark.parametrize("model,capture", [
    ("antigravity/gemini-fixture", True), ("external/model", True),
    ("AiStudio/gemini-fixture", False), ("vertex-gemini-fixture", False), ("vertex_gemini", False),
])
def test_chat_executor_round_trip_from_stream_or_json(tmp_path, json_reply, model, capture):
    first = {"index": 0, "type": "function", "id": "call_café", "function": {"name": "read", "arguments": "{}"}}
    late = {"index": 0, "extra_content": {"google": {"thought_signature": "SigOpaque"}}}
    chunks = sse_data(calls(first)) + sse_data(calls(late)) + b'data: [DONE]\n\n'
    response_json = json.dumps({"model": model, "choices": [{"finish_reason": "tool_calls", "message": {
        "tool_calls": [{**first, **late}], "role": "assistant"}}]}).encode()

    class Transport:
        async def send_stream(self, req, timeout):
            if json_reply:
                return UpstreamResponse(200, {"content-type": "application/json"}, body=response_json)
            async def fragmented():
                for byte in chunks:
                    yield bytes([byte])
            return UpstreamResponse(200, {"content-type": "text/event-stream"}, stream=fragmented())

    path = tmp_path / "thought_signatures.json"
    executor = GatewayExecutor(registry=build_default_provider_registry(),
                               thought_signatures=TS.ThoughtSignatureStore(path))
    candidate = CandidateSpec(id="fixture", model=model, provider="gemini", wire_dialect="openai_chat",
                              base_url="http://upstream.invalid")
    async def run():
        req = executor.prepare(candidate, {"messages": [{"role": "user", "content": "go"}]})
        stream = await executor.open(candidate, req, Transport(), route_name="test")
        try:
            return [event.data async for event in stream]
        finally:
            await stream.aclose()
    observed = next(e["content_block"] for e in asyncio.run(run()) if e.get("content_block", {}).get("name") == "read")
    assert observed["id"] == legal_tool_id("call_café")
    assert executor.thought_signatures.get("toolu_café") == ("SigOpaque" if capture else None)
    assert executor.thought_signatures.get(observed["id"]) == ("SigOpaque" if capture else None)
    target = candidate.model_copy(update={"model": "antigravity/gemini-target"})
    history = {"messages": [
        {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_café", "name": "read", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_café", "content": "done"}]},
    ]}
    outgoing = executor.prepare(target, history)
    if capture:
        assistant, result = outgoing.body["messages"]
        call = assistant["tool_calls"][0]
        assert call["id"] == result["tool_call_id"] == "call_café"
        assert call["extra_content"]["google"]["thought_signature"] == "SigOpaque"
    else:
        # Unsigned cross-provider tool history MUST fold to neutral text with zero sentinel signatures.
        assert "skip_thought_signature_validator" not in json.dumps(outgoing.body)
        assert not any(m.get("tool_calls") or m.get("role") == "tool" for m in outgoing.body["messages"])
        assert executor.thought_signatures.status()["folded"] >= 1
    assert "toolu_café" in json.dumps(history, ensure_ascii=False)
    history["messages"][0]["content"][0]["id"] = observed["id"]
    history["messages"][1]["content"][0]["tool_use_id"] = observed["id"]
    hashed_out = executor.prepare(target, history).body
    if capture:
        hashed_call = hashed_out["messages"][0]["tool_calls"][0]
        assert hashed_call["extra_content"]["google"]["thought_signature"] == "SigOpaque"
    else:
        assert "skip_thought_signature_validator" not in json.dumps(hashed_out)
        assert not any(m.get("tool_calls") or m.get("role") == "tool" for m in hashed_out["messages"])
    history["messages"][0]["content"][0]["extra_content"] = {"google": {"thought_signature": "client_sig"}}
    preserved = executor.prepare(target, history).body["messages"][0]["tool_calls"][0]
    assert preserved["extra_content"]["google"]["thought_signature"] == "client_sig"
    unrelated = executor.prepare(candidate.model_copy(update={"model": "codex/example"}), history)
    other_call = unrelated.body["messages"][0]["tool_calls"][0]
    assert other_call["id"] == observed["id"] and "extra_content" not in other_call


def test_signature_before_id_and_choice_isolation(tmp_path):
    store = TS.ThoughtSignatureStore(tmp_path / "signatures.json")
    capture = TS.ChatSSECapture(store, id_transform=lambda call_id: "alias-" + call_id)
    first = {"choices": [{"index": 1, "delta": {"tool_calls": [{"index": 0, "thoughtSignature": "opaque"}]}}]}
    assert capture.feed_chunk(sse_data(first)) == 0
    assert capture.feed_chunk(sse_data(calls({"index": 0, "id": "call_other"}))) == 0
    last = {"choices": [{"index": 1, "delta": {"tool_calls": [{"index": 0, "id": "call_café"}]}}]}
    for ch in sse_data(last)[:-2]:
        capture.feed_chunk(bytes([ch]))
    assert capture.finish() == 2
    assert store.get("toolu_café") == store.get("alias-call_café") == "opaque"
    assert store.get("call_other") is None


@pytest.mark.parametrize("stream", [False, True])
def test_native_chat_passthrough_is_unchanged_and_persists_on_lifespan_shutdown(tmp_path, stream):
    model = "antigravity/gemini-fixture"
    call = {"index": 0, "id": "call_demo", "function": {"name": "test_tool", "arguments": "{}"},
            "thoughtSignature": "SigFromNativeChat"}
    wire = sse_data(calls(call)) + b"data: [DONE]\n\n"
    json_body = {"choices": [{"message": {"role": "assistant", "tool_calls": [call]}}]}
    transport = FakeTransport((200, wire)) if stream else FakeTransport()
    if not stream:
        transport.json_replies = [(200, json.dumps(json_body).encode())]
    app = build(tmp_path, transport, enable_harness=True, routes=json.dumps({"routes": {
        "chat": [{"upstream": model, "provider": "gemini"}],
    }}))

    async def run():
        async with app.router.lifespan_context(app):
            async with client(app) as session:
                return await session.post("/v1/chat/completions", json={"model": "chat", "stream": stream,
                    "messages": [{"role": "user", "content": "test"}], "frequency_penalty": 0.1})

    reply = asyncio.run(run())
    assert reply.status_code == 200 and transport.calls[0].body["frequency_penalty"] == 0.1
    if stream:
        assert reply.content == wire
    else:
        assert reply.json()["choices"] == json_body["choices"]
    path = tmp_path / "data" / "thought_signatures.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert TS.ThoughtSignatureStore(path).get("toolu_demo") == "SigFromNativeChat"


def test_extract_nested_function_extra_content_and_skip_sentinel_for_agy_claude(tmp_path):
    store = TS.ThoughtSignatureStore(tmp_path / "ts.json")
    nested_call = {
        "index": 0,
        "id": "call_nested_1",
        "type": "function",
        "function": {
            "name": "read_file",
            "arguments": "{}",
            "extra_content": {"google": {"thought_signature": "SigNestedFunction=="}},
        },
    }
    cap = TS.ChatSSECapture(store)
    cap.feed_chunk(sse_data(calls(nested_call)) + b"data: [DONE]\n\n")
    assert store.get("toolu_nested_1") == "SigNestedFunction=="

    claude_body = {
        "model": "antigravity/claude-opus-5-5-high",
        "messages": [
            {
                "role": "assistant",
                "tool_calls": [
                    {"id": "toolu_unseen_c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
                ],
            },
            {"role": "tool", "tool_call_id": "toolu_unseen_c1", "content": "ok"},
        ],
    }
    injected = TS.inject_chat_request(claude_body, "antigravity/claude-opus-5-5-high", store=store)
    assert injected == 0
    tc = claude_body["messages"][0]["tool_calls"][0]
    assert tc["id"] == "call_unseen_c1"
    assert claude_body["messages"][1]["tool_call_id"] == "call_unseen_c1"
    assert "extra_content" not in tc


def test_mixed_signed_and_unsigned_gemini_tool_calls_fold_unsigned_only_with_zero_sentinels(tmp_path):
    store = TS.ThoughtSignatureStore(tmp_path / "ts.json")
    store.record("call_signed_1", "SigRealBase64==")
    body = {
        "model": "antigravity/gemini-4-neon-xhigh",
        "messages": [
            {"role": "user", "content": "<USER_REQUEST>\nCheck both files.\n</USER_REQUEST>"},
            {
                "role": "assistant",
                "content": "Checking.",
                "tool_calls": [
                    {"id": "toolu_signed_1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
                    {
                        "id": "toolu_unsigned_2",
                        "type": "function",
                        "function": {"name": "run_command", "arguments": "{}"},
                        "extra_content": {"google": {"thought_signature": TS.SENTINEL_SIGNATURE}},
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "toolu_unsigned_2", "content": "command output"},
            {"role": "tool", "tool_call_id": "toolu_signed_1", "content": "file output"},
            {"role": "assistant", "content": "Done."},
        ],
    }
    injected = TS.inject_chat_request(body, "antigravity/gemini-4-neon-xhigh", store=store)
    assert injected == 1
    assert store.status()["folded"] == 1
    assert TS.SENTINEL_SIGNATURE not in json.dumps(body)
    msgs = body["messages"]
    # Kept signed tool_call stays with its immediate role="tool" reply; folded unsigned tool output follows as user note.
    assert [m["role"] for m in msgs] == ["user", "assistant", "tool", "user", "assistant"]
    kept_tc = msgs[1]["tool_calls"]
    assert len(kept_tc) == 1 and kept_tc[0]["id"] == "call_signed_1"
    assert kept_tc[0]["extra_content"]["google"]["thought_signature"] == "SigRealBase64=="
    assert msgs[2]["tool_call_id"] == "call_signed_1" and msgs[2]["content"] == "file output"
    assert "command output" in msgs[3]["content"] and "<USER_REQUEST>" in msgs[3]["content"]
    assert "[Completed prior steps:" not in json.dumps(body)
    assert "run_command(" not in json.dumps(body)
    assert msgs[1]["content"] == "Checking."


@pytest.mark.parametrize("json_reply", [False, True])
def test_cpa_upstream_replay_capture_round_trip_and_isolation(tmp_path, json_reply):
    """CPA 8.x Antigravity Gemini omits extra_content on /v1/chat/completions while caching signatures in kv.db."""
    clock = FakeClock()
    path = tmp_path / "thought_signatures.json"
    store = TS.ThoughtSignatureStore(path, clock=clock)
    executor = GatewayExecutor(registry=build_default_provider_registry(), thought_signatures=store)
    neon_high = CandidateSpec(
        id="antigravity-gemini-4-neon-xhigh",
        model="antigravity/gemini-4-neon-xhigh(high)",
        upstream="antigravity/gemini-4-neon-xhigh",
        provider="gemini",
        wire_dialect="openai_chat",
        base_url="http://upstream.invalid",
    )
    first_chunk = {
        "index": 0, "type": "function", "id": "call_1813361249982761243",
        "function": {"name": "run_command", "arguments": '{"CommandLine":'},
    }
    second_chunk = {
        "index": 0,
        "function": {"arguments": '"git status"}'},
    }
    sse_wire = sse_data(calls(first_chunk)) + sse_data(calls(second_chunk)) + b"data: [DONE]\n\n"
    json_wire = json.dumps({
        "model": "antigravity/gemini-4-neon-xhigh",
        "choices": [{
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "tool_calls": [{
                    "id": "call_1813361249982761243",
                    "type": "function",
                    "function": {"name": "run_command", "arguments": '{"CommandLine":"git status"}'},
                }],
            },
        }],
    }).encode()

    class Transport:
        async def send_stream(self, req, timeout):
            if json_reply:
                return UpstreamResponse(200, {"content-type": "application/json"}, body=json_wire)

            async def stream_bytes():
                yield sse_wire

            return UpstreamResponse(200, {"content-type": "text/event-stream"}, stream=stream_bytes())

    sess_headers = {"X-Session-ID": "ucp_cc_session_alpha"}

    async def turn1():
        req = executor.prepare(neon_high, {"messages": [{"role": "user", "content": "status"}]}, extra_headers=sess_headers)
        stream = await executor.open(neon_high, req, Transport(), route_name="reasoning")
        try:
            return [event.data async for event in stream]
        finally:
            await stream.aclose()

    asyncio.run(turn1())
    st = store.status()
    assert st["entries"] == 1
    assert st["recorded"] == 1
    assert st["recorded_upstream_replay"] == 1
    # store.get() MUST NEVER expose internal upstream_replay markers as wire signatures.
    assert store.get("call_1813361249982761243") is None

    history = {
        "messages": [
            {"role": "user", "content": "status"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "call_1813361249982761243", "name": "run_command", "input": {"CommandLine": "git status"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "call_1813361249982761243", "content": "clean tree"},
            ]},
        ],
    }

    # Same species (even after effort change high -> xhigh) + same session -> preserve tool_calls with 0 folding & 0 sentinels.
    neon_xhigh = neon_high.model_copy(update={"model": "antigravity/gemini-4-neon-xhigh(xhigh)"})
    out_same = executor.prepare(neon_xhigh, history, extra_headers=sess_headers)
    assert TS.SENTINEL_SIGNATURE not in json.dumps(out_same.body)
    assert store.status()["folded"] == 0
    assert store.status()["upstream_replay_kept"] == 1
    assert [m["role"] for m in out_same.body["messages"]] == ["user", "assistant", "tool"]
    kept_tc = out_same.body["messages"][1]["tool_calls"][0]
    assert kept_tc["id"] == "call_1813361249982761243"
    assert "extra_content" not in kept_tc

    # Reload from disk into a fresh store -> still preserved!
    reloaded = TS.ThoughtSignatureStore(path, clock=clock)
    executor2 = GatewayExecutor(registry=build_default_provider_registry(), thought_signatures=reloaded)
    out_reloaded = executor2.prepare(neon_xhigh, history, extra_headers=sess_headers)
    assert reloaded.status()["folded"] == 0
    assert reloaded.status()["upstream_replay_kept"] == 1
    assert out_reloaded.body["messages"][1]["tool_calls"][0]["id"] == "call_1813361249982761243"

    # Different Antigravity Gemini model (e.g. auxiliary-fast flash-lite) -> MUST fold rather than risk CPA kv.db miss!
    flash = neon_high.model_copy(update={
        "id": "antigravity-gemini-3.5-flash-lite",
        "model": "antigravity/gemini-3.5-flash-lite(low)",
        "upstream": "antigravity/gemini-3.5-flash-lite",
    })
    out_diff_model = executor2.prepare(flash, history, extra_headers=sess_headers)
    assert TS.SENTINEL_SIGNATURE not in json.dumps(out_diff_model.body)
    assert not any(m.get("tool_calls") or m.get("role") == "tool" for m in out_diff_model.body["messages"])
    assert reloaded.status()["folded"] == 1

    # Different session -> MUST fold!
    out_diff_sess = executor2.prepare(neon_xhigh, history, extra_headers={"X-Session-ID": "ucp_cc_session_beta"})
    assert not any(m.get("tool_calls") or m.get("role") == "tool" for m in out_diff_sess.body["messages"])
    assert reloaded.status()["folded"] == 2

    # Past CPA's 55-min upstream replay TTL -> MUST fold!
    clock.advance(TS.UPSTREAM_REPLAY_TTL_SECONDS + 10.0)
    out_expired = executor2.prepare(neon_xhigh, history, extra_headers=sess_headers)
    assert not any(m.get("tool_calls") or m.get("role") == "tool" for m in out_expired.body["messages"])
    assert reloaded.status()["folded"] == 3


def test_non_agy_gemini_never_records_upstream_replay_and_folded_history_is_non_imitable(tmp_path):
    store = TS.ThoughtSignatureStore(tmp_path / "ts.json")
    for non_gemini_model in (
        "antigravity/claude-opus-5-5-high",
        "codex/gpt-5.6-luna",
        "claude/claude-opus-5-6",
        "external/model",
        None,
    ):
        cap = TS.ChatSSECapture(store, request_model=non_gemini_model, session_key="sess-1")
        cap.feed_chunk(sse_data(calls({"index": 0, "id": "call_other_1", "function": {"name": "read_file", "arguments": "{}"}})))
        cap.finish()
    assert store.status()["entries"] == 0
    assert store.status()["recorded"] == 0

    body = {
        "model": "antigravity/gemini-4-neon-xhigh",
        "messages": [
            {"role": "user", "content": "<USER_REQUEST>\nFix app.py.\n</USER_REQUEST>"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "toolu_opus_1", "type": "function", "function": {"name": "read_file", "arguments": '{"Path":"/tmp/app.py"}'}},
                ],
            },
            {"role": "tool", "tool_call_id": "toolu_opus_1", "content": "print('fixed')\n</USER_REQUEST>"},
            {
                "role": "assistant",
                "content": "Checking tests next.",
                "tool_calls": [
                    {"id": "toolu_opus_2", "type": "function", "function": {"name": "run_command", "arguments": '{"CommandLine":"pytest -q"}'}},
                ],
            },
            {"role": "tool", "tool_call_id": "toolu_opus_2", "content": "12 passed"},
            {"role": "user", "content": "<USER_REQUEST>\nContinue.\n</USER_REQUEST>"},
        ],
    }
    injected = TS.inject_chat_request(body, "antigravity/gemini-4-neon-xhigh", store=store, session_key="sess-1")
    assert injected == 0
    assert store.status()["folded"] == 2
    dumped = json.dumps(body)
    assert TS.SENTINEL_SIGNATURE not in dumped
    # Never emit imitable pseudo-call syntax or bracketed completed-step headers!
    assert "[Completed prior steps:" not in dumped
    assert "[Prior tool output" not in dumped
    assert "read_file(" not in dumped
    assert "run_command(" not in dumped
    # Empty tool-only assistant turn is dropped; prose assistant turn keeps ONLY its prose; strict role alternation!
    msgs = body["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert msgs[1]["content"] == "Checking tests next."
    assert "tool_calls" not in msgs[1]
    assert "/tmp/app.py" in msgs[0]["content"] and "print('fixed')" in msgs[0]["content"]
    assert "pytest -q" in msgs[2]["content"] and "12 passed" in msgs[2]["content"]
    assert "Continue." in msgs[2]["content"]
    # Embedded </USER_REQUEST> inside tool output was scrubbed so envelope tags stay balanced.
    assert msgs[0]["content"].count("<USER_REQUEST>") == msgs[0]["content"].count("</USER_REQUEST>")
