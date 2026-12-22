"""Wave 6b parity tests: wire codecs, SSE translators, ProviderRegistry, and PostgresPerfStore."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from copy import deepcopy
import json
from pathlib import Path
import re
import sys
import threading
import types
from typing import Any

import httpx
import pytest

from mpcore.credentials import CredentialBroker, SecretRef, SecretValue
from mpgateway.__main__ import _build_pg_store_from_ref, _parse_dsn_ref, build_runtime_app
from mpgateway.admission import AdmissionBarrier
from mpgateway.app import create_gateway_app
from mpgateway.codecs import (
    GeminiSseToAnthropic,
    OpenAIChatSseToAnthropic,
    OpenAIResponsesSseToAnthropic,
    UpstreamProtocolError,
    anthropic_to_gemini,
    anthropic_to_openai_chat,
    anthropic_to_openai_responses,
    gemini_to_anthropic,
    openai_chat_to_anthropic,
    openai_responses_to_anthropic,
)
from mpgateway.config import CandidateSpec, GatewayConfig, GatewayConfigLoader, RouteSpec
from mpgateway.executor import GatewayExecutor, UpstreamResponse
from mpgateway.routing import InboundRequest, RouteRunner
from mpgateway.perf_pg import PostgresPerfStore
from mpgateway.providers import (
    GeminiAdapter,
    OpenAIChatAdapter,
    OpenAIResponsesAdapter,
    PassthroughAdapter,
    ProviderRegistry,
    ProviderRequest,
    _gemini_request_url,
    build_default_provider_registry,
)
from mpgateway.telemetry import BoundedTelemetrySink, PerfEvent


# ---------------------------------------------------------------------------
# 1. Anthropic <-> OpenAI Chat Completions Codec & SSE Translator
# ---------------------------------------------------------------------------


def test_anthropic_to_openai_chat_full_mapping() -> None:
    payload = {
        "model": "public-route",
        "system": [
            {"type": "text", "text": "System line 1."},
            {"type": "text", "text": "System line 2."},
        ],
        "messages": [
            {"role": "user", "content": "Check weather in Tokyo."},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Calling weather tool."},
                    {
                        "type": "tool_use",
                        "id": "toolu_01",
                        "name": "get_weather",
                        "input": {"city": "Tokyo", "units": "celsius"},
                    },
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_01",
                        "content": [{"type": "text", "text": "21C clear"}],
                    },
                    {"type": "text", "text": "Thanks, summarize briefly."},
                ],
            },
        ],
        "tools": [
            {
                "name": "get_weather",
                "description": "Lookup forecast",
                "input_schema": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
            }
        ],
        "tool_choice": {"type": "tool", "name": "get_weather"},
        "max_tokens": 512,
        "temperature": 0.25,
        "top_p": 0.9,
        "stop_sequences": ["END"],
        "stream": True,
    }
    original = deepcopy(payload)

    converted = anthropic_to_openai_chat(payload, model="gpt-5", effort="high")

    assert payload == original
    assert converted["model"] == "gpt-5"
    assert converted["max_tokens"] == 512
    assert converted["temperature"] == 0.25
    assert converted["top_p"] == 0.9
    assert converted["stop"] == ["END"]
    assert converted["stream"] is True
    assert converted["reasoning_effort"] == "high"
    assert converted["tool_choice"] == {"type": "function", "function": {"name": "get_weather"}}
    assert converted["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Lookup forecast",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
            },
        }
    ]
    assert converted["messages"] == [
        {"role": "system", "content": "System line 1.\nSystem line 2."},
        {"role": "user", "content": "Check weather in Tokyo."},
        {
            "role": "assistant",
            "content": "Calling weather tool.",
            "tool_calls": [
                {
                    "id": "toolu_01",
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "arguments": '{"city":"Tokyo","units":"celsius"}',
                    },
                }
            ],
        },
        {"role": "tool", "tool_call_id": "toolu_01", "content": "21C clear"},
        {"role": "user", "content": "Thanks, summarize briefly."},
    ]


@pytest.mark.parametrize(
    ("finish_reason", "message", "expected_stop", "expected_content"),
    [
        (
            "stop",
            {"role": "assistant", "content": "Sunny and 21C."},
            "end_turn",
            [{"type": "text", "text": "Sunny and 21C."}],
        ),
        (
            "length",
            {"role": "assistant", "content": "Truncated"},
            "max_tokens",
            [{"type": "text", "text": "Truncated"}],
        ),
        (
            "tool_calls",
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_abc",
                        "type": "function",
                        "function": {"name": "search", "arguments": '{"q":"status"}'},
                    }
                ],
            },
            "tool_use",
            [{"type": "tool_use", "id": "call_abc", "name": "search", "input": {"q": "status"}}],
        ),
        (
            "content_filter",
            {"role": "assistant", "content": None, "refusal": "Policy blocked."},
            "refusal",
            [{"type": "text", "text": "Policy blocked."}],
        ),
    ],
)
def test_openai_chat_to_anthropic_response_variants(
    finish_reason: str,
    message: dict[str, Any],
    expected_stop: str,
    expected_content: list[dict[str, Any]],
) -> None:
    response = {
        "id": "chatcmpl-123",
        "model": "gpt-5",
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": {
            "prompt_tokens": 42,
            "completion_tokens": 17,
            "prompt_tokens_details": {"cached_tokens": 12},
        },
    }
    converted = openai_chat_to_anthropic(response, model="fallback-model")
    assert converted["id"] == "chatcmpl-123"
    assert converted["type"] == "message"
    assert converted["role"] == "assistant"
    assert converted["model"] == "gpt-5"
    assert converted["stop_reason"] == expected_stop
    assert converted["content"] == expected_content
    assert converted["usage"] == {
        "input_tokens": 30,
        "output_tokens": 17,
        "cache_read_input_tokens": 12,
    }


def test_openai_chat_to_anthropic_rejects_error_envelope() -> None:
    with pytest.raises(UpstreamProtocolError) as caught:
        openai_chat_to_anthropic({"error": {"type": "server_error", "message": "boom"}}, model="gpt-5")
    assert caught.value.error_payload == {"type": "server_error", "message": "boom"}


def test_openai_chat_sse_translator_text_and_tool_calls() -> None:
    translator = OpenAIChatSseToAnthropic(model="gpt-5")
    events: list[dict[str, Any]] = []

    # Reasoning alone MUST NOT set has_visible_content.
    events.extend(
        translator.feed_event(
            {
                "id": "chatcmpl-stream",
                "model": "gpt-5",
                "choices": [{"index": 0, "delta": {"reasoning_content": "plan"}, "finish_reason": None}],
            }
        )
    )
    assert translator.has_visible_content is False

    # Visible text flips has_visible_content.
    events.extend(
        translator.feed_event(
            {
                "id": "chatcmpl-stream",
                "model": "gpt-5",
                "choices": [{"index": 0, "delta": {"content": "Hello"}, "finish_reason": None}],
            }
        )
    )
    assert translator.has_visible_content is True

    # Tool call chunk closes text block and streams input_json_delta.
    events.extend(
        translator.feed_event(
            {
                "id": "chatcmpl-stream",
                "model": "gpt-5",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "calc", "arguments": '{"x":'},
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ],
            }
        )
    )
    events.extend(
        translator.feed_event(
            {
                "id": "chatcmpl-stream",
                "model": "gpt-5",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [{"index": 0, "function": {"arguments": "7}"}}]
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 25},
            }
        )
    )
    events.extend(translator.finish())
    assert translator.finish() == []

    types = [ev["type"] for ev in events]
    assert types[0] == "message_start"
    assert types[-2:] == ["message_delta", "message_stop"]
    assert events[-2]["delta"]["stop_reason"] == "tool_use"
    assert events[-2]["usage"]["output_tokens"] == 25
    assert any(
        ev["type"] == "content_block_delta" and ev["delta"] == {"type": "thinking_delta", "thinking": "plan"}
        for ev in events
    )
    assert any(
        ev["type"] == "content_block_delta" and ev["delta"] == {"type": "text_delta", "text": "Hello"}
        for ev in events
    )
    json_deltas = [
        ev["delta"]["partial_json"]
        for ev in events
        if ev["type"] == "content_block_delta" and ev["delta"].get("type") == "input_json_delta"
    ]
    assert "".join(json_deltas) == '{"x":7}'


def test_openai_chat_sse_translator_never_fabricates_message_stop_after_error() -> None:
    translator = OpenAIChatSseToAnthropic(model="gpt-5")
    first = translator.feed_event(
        {"id": "c1", "choices": [{"index": 0, "delta": {"content": "Hi"}, "finish_reason": None}]}
    )
    assert any(ev["type"] == "content_block_delta" for ev in first)

    err_events = translator.feed_event({"error": {"type": "rate_limit_error", "message": "slow down"}})
    assert translator.has_error is True
    assert err_events == [{"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}}]

    # Negative control: finish() and any trailing events MUST NOT emit message_stop.
    assert translator.finish() == []
    assert translator.feed_event({"choices": [{"index": 0, "delta": {"content": "ignored"}}]}) == []


# ---------------------------------------------------------------------------
# 2. Anthropic <-> OpenAI Responses Codec
# ---------------------------------------------------------------------------


def test_anthropic_to_openai_responses_and_back_with_null_error() -> None:
    req = {
        "system": "Be concise.",
        "messages": [
            {"role": "user", "content": "Compute sum."},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "call_sum", "name": "add", "input": {"a": 2, "b": 3}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "call_sum", "content": "5"},
                ],
            },
        ],
        "tools": [
            {"name": "add", "description": "Add ints", "input_schema": {"type": "object", "properties": {}}},
        ],
        "tool_choice": {"type": "any"},
        "max_tokens": 256,
    }
    encoded = anthropic_to_openai_responses(req, model="o4-mini", effort="medium")
    assert encoded["model"] == "o4-mini"
    assert encoded["instructions"] == "Be concise."
    assert encoded["reasoning"] == {"effort": "medium"}
    assert encoded["max_output_tokens"] == 256
    assert encoded["tool_choice"] == "required"
    assert encoded["input"] == [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Compute sum."}]},
        {"type": "function_call", "call_id": "call_sum", "name": "add", "arguments": '{"a":2,"b":3}'},
        {"type": "function_call_output", "call_id": "call_sum", "output": "5"},
    ]

    # Critical invariant: normal Responses API completion carries `"error": null`.
    upstream_resp = {
        "id": "resp_01",
        "model": "o4-mini",
        "status": "completed",
        "error": None,
        "output": [
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Added 2 + 3"}]},
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "The sum is 5."}],
            },
            {
                "type": "function_call",
                "call_id": "call_next",
                "name": "report",
                "arguments": '{"total":5}',
            },
        ],
        "usage": {
            "input_tokens": 20,
            "output_tokens": 11,
            "input_tokens_details": {"cached_tokens": 4},
        },
    }
    decoded = openai_responses_to_anthropic(upstream_resp, model="o4-mini")
    assert decoded["id"] == "resp_01"
    assert decoded["stop_reason"] == "tool_use"
    assert decoded["content"] == [
        {"type": "thinking", "thinking": "Added 2 + 3"},
        {"type": "text", "text": "The sum is 5."},
        {"type": "tool_use", "id": "call_next", "name": "report", "input": {"total": 5}},
    ]
    assert decoded["usage"] == {
        "input_tokens": 16,
        "output_tokens": 11,
        "cache_read_input_tokens": 4,
    }


def test_openai_responses_non_null_error_is_rejected() -> None:
    with pytest.raises(UpstreamProtocolError) as caught:
        openai_responses_to_anthropic(
            {
                "id": "resp_err",
                "status": "failed",
                "error": {"code": "server_error", "message": "upstream failed"},
                "output": [],
            },
            model="o4-mini",
        )
    assert caught.value.error_payload == {"code": "server_error", "message": "upstream failed"}


# ---------------------------------------------------------------------------
# 3. Anthropic <-> Google Gemini Codec & SSE Translator (Strict Thought Isolation)
# ---------------------------------------------------------------------------


def test_anthropic_to_gemini_roundtrip_tools_and_system() -> None:
    payload = {
        "system": "You are precise.",
        "messages": [
            {"role": "user", "content": "Fetch item 9."},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "internal step", "signature": "sig-abc"},
                    {"type": "tool_use", "id": "t1", "name": "fetch_item", "input": {"id": 9}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "Item 9 OK"},
                ],
            },
        ],
        "tools": [
            {
                "name": "fetch_item",
                "description": "Fetch by ID",
                "input_schema": {"type": "object", "properties": {"id": {"type": "integer"}}},
            }
        ],
        "max_tokens": 1024,
        "temperature": 0.1,
    }
    req = anthropic_to_gemini(payload, model="gemini-2.5-pro")
    assert req["systemInstruction"] == {"parts": [{"text": "You are precise."}]}
    assert req["generationConfig"] == {"maxOutputTokens": 1024, "temperature": 0.1}
    assert req["tools"] == [
        {
            "functionDeclarations": [
                {
                    "name": "fetch_item",
                    "description": "Fetch by ID",
                    "parameters": {"type": "object", "properties": {"id": {"type": "integer"}}},
                }
            ]
        }
    ]
    assert req["contents"] == [
        {"role": "user", "parts": [{"text": "Fetch item 9."}]},
        {
            "role": "model",
            "parts": [
                {"text": "internal step", "thought": True, "thoughtSignature": "sig-abc"},
                {"functionCall": {"name": "fetch_item", "args": {"id": 9}}},
            ],
        },
        {
            "role": "user",
            "parts": [{"functionResponse": {"name": "fetch_item", "response": {"content": "Item 9 OK"}}}],
        },
    ]


def test_gemini_thought_part_never_leaks_into_plain_text_block() -> None:
    """CRITICAL INVARIANT: thought=True parts must stay strictly in thinking blocks."""
    secret_thought = "SECRET_CHAIN_OF_THOUGHT_MUST_NOT_LEAK"
    visible_answer = "Public final answer."
    gemini_resp = {
        "responseId": "gem_resp_1",
        "modelVersion": "gemini-2.5-pro",
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {
                            "text": secret_thought,
                            "thought": True,
                            "thoughtSignature": "opaque-gem-sig-001",
                        },
                        {"text": visible_answer},
                        {"functionCall": {"name": "lookup", "args": {"k": "v"}}},
                    ],
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 55,
            "candidatesTokenCount": 33,
            "cachedContentTokenCount": 10,
        },
    }

    converted = gemini_to_anthropic(gemini_resp, model="gemini-2.5-pro")
    assert converted["id"] == "gem_resp_1"
    assert converted["stop_reason"] == "tool_use"
    assert converted["content"] == [
        {"type": "thinking", "thinking": secret_thought, "signature": "opaque-gem-sig-001"},
        {"type": "text", "text": visible_answer},
        {"type": "tool_use", "id": "toolu_gemini_1", "name": "lookup", "input": {"k": "v"}},
    ]
    plain_texts = [b["text"] for b in converted["content"] if b["type"] == "text"]
    assert all(secret_thought not in text for text in plain_texts)
    assert converted["usage"] == {
        "input_tokens": 45,
        "output_tokens": 33,
        "cache_read_input_tokens": 10,
    }


@pytest.mark.parametrize("finish_reason", ["SAFETY", "PROHIBITED_CONTENT"])
def test_gemini_safety_finish_reason_maps_to_refusal(finish_reason: str) -> None:
    converted = gemini_to_anthropic(
        {"candidates": [{"content": {"parts": []}, "finishReason": finish_reason}]},
        model="gemini-2.5-pro",
    )
    assert converted["stop_reason"] == "refusal"


def test_gemini_sse_translator_isolates_thoughts_and_tracks_visible_content() -> None:
    translator = GeminiSseToAnthropic(model="gemini-2.5-pro")
    secret_thought = "HIDDEN_GEMINI_REASONING"

    ev1 = translator.feed_event(
        {
            "responseId": "gem_s1",
            "modelVersion": "gemini-2.5-pro",
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": secret_thought,
                                "thought": True,
                                "thoughtSignature": "sig-stream-9",
                            }
                        ]
                    }
                }
            ],
        }
    )
    # Thought chunk alone MUST NOT count as visible content or emit any text_delta.
    assert translator.has_visible_content is False
    assert not any(
        ev["type"] == "content_block_delta" and ev["delta"].get("type") == "text_delta"
        for ev in ev1
    )
    assert any(
        ev["type"] == "content_block_delta"
        and ev["delta"] == {"type": "thinking_delta", "thinking": secret_thought}
        for ev in ev1
    )
    assert any(
        ev["type"] == "content_block_delta"
        and ev["delta"] == {"type": "signature_delta", "signature": "sig-stream-9"}
        for ev in ev1
    )

    ev2 = translator.feed_event(
        {
            "candidates": [
                {
                    "content": {"parts": [{"text": "Visible answer."}]},
                    "finishReason": "STOP",
                }
            ],
            "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 14},
        }
    )
    assert translator.has_visible_content is True
    ev3 = translator.finish()
    all_events = ev1 + ev2 + ev3

    # Verify thinking block closes before text block opens, and thought text never enters text_delta.
    text_deltas = [
        ev["delta"]["text"]
        for ev in all_events
        if ev["type"] == "content_block_delta" and ev["delta"].get("type") == "text_delta"
    ]
    assert text_deltas == ["Visible answer."]
    assert all(secret_thought not in t for t in text_deltas)
    assert [ev["type"] for ev in ev3] == ["content_block_stop", "message_delta", "message_stop"]
    assert ev3[1]["delta"]["stop_reason"] == "end_turn"
    assert ev3[1]["usage"]["output_tokens"] == 14


def test_gemini_sse_translator_error_suppresses_message_stop() -> None:
    translator = GeminiSseToAnthropic(model="gemini-2.5-pro")
    err_ev = translator.feed_event({"error": {"code": 500, "status": "INTERNAL", "message": "backend fault"}})
    assert translator.has_error is True
    assert err_ev[0]["type"] == "error"
    assert translator.finish() == []


# ---------------------------------------------------------------------------
# 4. ProviderRegistry Dispatch & Lossless Passthrough Preservation
# ---------------------------------------------------------------------------


def test_default_provider_registry_dispatch_and_lossless_claude_native() -> None:
    registry = build_default_provider_registry()
    assert isinstance(registry.get("claude_native"), PassthroughAdapter)
    assert isinstance(registry.get("cpa_anthropic"), PassthroughAdapter)
    assert isinstance(registry.get("openai_chat"), OpenAIChatAdapter)
    assert isinstance(registry.get("openai_responses"), OpenAIResponsesAdapter)
    assert isinstance(registry.get("gemini"), GeminiAdapter)

    # Empty ProviderRegistry remains 100% passthrough for backwards compatibility.
    empty_registry = ProviderRegistry()
    assert isinstance(empty_registry.get("openai_chat"), PassthroughAdapter)

    anthropic_payload = {
        "model": "public-alias",
        "system": "Keep system.",
        "messages": [{"role": "user", "content": "Hello"}],
        "anthropic_custom_extension": {"keep": True},
    }

    # 1) claude_native stays 100% lossless passthrough.
    native_cand = CandidateSpec(
        id="c1",
        provider="claude_native",
        model="claude-sonnet-4-5",
        base_url="https://api.example.invalid",
    )
    native_req = registry.prepare(native_cand, "anthropic", anthropic_payload, secret="k-native")
    assert native_req.url == "https://api.example.invalid/v1/messages"
    assert native_req.dialect == "anthropic"
    assert native_req.body["anthropic_custom_extension"] == {"keep": True}
    assert native_req.headers["x-api-key"] == "k-native"

    # 2) openai_chat adapter translates Anthropic -> OpenAI Chat.
    chat_cand = CandidateSpec(
        id="c2",
        provider="openai",
        model="gpt-5",
        base_url="https://openai.example.invalid",
        effort="high",
    )
    chat_req = OpenAIChatAdapter().prepare_request(chat_cand, "anthropic", anthropic_payload, secret="k-oai")
    assert chat_req.url == "https://openai.example.invalid/v1/chat/completions"
    assert chat_req.dialect == "openai"
    assert chat_req.body["messages"][0] == {"role": "system", "content": "Keep system."}
    assert chat_req.body["reasoning_effort"] == "high"
    assert chat_req.headers["authorization"] == "Bearer k-oai"

    # 3) openai_responses adapter translates Anthropic -> OpenAI Responses.
    resp_req = OpenAIResponsesAdapter().prepare_request(chat_cand, "anthropic", anthropic_payload, secret="k-resp")
    assert resp_req.url == "https://openai.example.invalid/v1/responses"
    assert resp_req.dialect == "responses"
    assert resp_req.body["instructions"] == "Keep system."
    assert resp_req.body["reasoning"] == {"effort": "high"}

    # 4) gemini adapter translates Anthropic -> Gemini generateContent / streamGenerateContent.
    gem_cand = CandidateSpec(
        id="c3",
        provider="aistudio",
        model="gemini-2.5-pro",
        base_url="https://gemini.example.invalid",
    )
    gem_req = GeminiAdapter().prepare_request(gem_cand, "anthropic", anthropic_payload, secret="k-gem")
    assert gem_req.url == "https://gemini.example.invalid/v1beta/models/gemini-2.5-pro:generateContent"
    assert gem_req.dialect == "gemini"
    assert gem_req.body["systemInstruction"] == {"parts": [{"text": "Keep system."}]}
    assert gem_req.headers["x-goog-api-key"] == "k-gem"

    gem_stream_req = GeminiAdapter().prepare_request(
        gem_cand,
        "anthropic",
        {**anthropic_payload, "stream": True},
        secret="k-gem",
    )
    assert gem_stream_req.url == "https://gemini.example.invalid/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse"


def test_provider_descriptor_preserves_same_wire_and_bridge_policy() -> None:
    """Wire selection precedes provider fallback without altering same-wire fields."""
    registry = build_default_provider_registry()
    candidate = CandidateSpec(
        id="bridge", provider="gemini", model="models/test-model", effort="high",
        wire_dialect="openai_chat", base_url="https://api.example.invalid/v1?alt=sse&keep=1",
    )
    payload = {"tool_choice": "auto", "messages": [{"role": "user", "content": "hello"}]}
    assert "tool_choice" not in registry.prepare(candidate, "anthropic", payload).body
    chat = registry.resolve_adapter(candidate)
    same_chat = chat.prepare_request(candidate, "openai", payload)
    assert same_chat.body == {**payload, "model": "models/test-model", "reasoning_effort": "high"}
    assert same_chat.body["messages"] is not payload["messages"]
    assert chat.decode_json("openai", {"error": "opaque"}, "alias") == {"error": "opaque"}
    assert chat.create_stream_translator("openai", "alias") is None
    assert isinstance(chat.create_stream_translator("anthropic", "alias"), OpenAIChatSseToAnthropic)

    fallback = candidate.model_copy(update={"wire_dialect": "passthrough"})
    gemini = registry.resolve_adapter(fallback)
    assert isinstance(gemini, GeminiAdapter)
    assert not isinstance(chat, PassthroughAdapter) and not isinstance(gemini, PassthroughAdapter)
    raw = {"contents": [{"parts": [{"text": "hello"}]}], "model": "keep-me", "stream": False}
    same_gemini = registry.prepare(fallback, "gemini", raw)
    assert same_gemini.url == "https://api.example.invalid/v1/models/test-model:generateContent?keep=1"
    assert same_gemini.body == raw
    assert same_gemini.body["contents"] is not raw["contents"]


# ---------------------------------------------------------------------------
# 5. PostgreSQL ucp_perf Store (Strict PEP-249 Fake DB Verification)
# ---------------------------------------------------------------------------


class _FakePgDatabase:
    """In-memory PEP-249 PostgreSQL simulator validating exact ucp_perf SQL and transactions."""

    def __init__(self) -> None:
        self.schema_created = False
        self.records_table_created = False
        self.state_table_created = False
        self.indexes: list[str] = []
        self.rows: dict[str, dict[str, Any]] = {}
        self.state: dict[str, Any] | None = None
        self.executed_sql: list[tuple[str, tuple[Any, ...] | None]] = []
        self.commits = 0
        self.rollbacks = 0
        self.fail_on_event_id: str | None = None

    def connect(self) -> _FakePgConnection:
        return _FakePgConnection(self)


class _FakePgConnection:
    def __init__(self, db: _FakePgDatabase) -> None:
        self._db = db
        self.closed = False
        self._staged_rows: dict[str, dict[str, Any]] = deepcopy(db.rows)
        self._staged_state: dict[str, Any] | None = deepcopy(db.state)
        self._staged_flags = {
            "schema": db.schema_created,
            "records": db.records_table_created,
            "state": db.state_table_created,
            "indexes": list(db.indexes),
        }

    def cursor(self) -> _FakePgCursor:
        assert not self.closed
        return _FakePgCursor(self)

    def commit(self) -> None:
        self._db.rows = self._staged_rows
        self._db.state = self._staged_state
        self._db.schema_created = self._staged_flags["schema"]
        self._db.records_table_created = self._staged_flags["records"]
        self._db.state_table_created = self._staged_flags["state"]
        self._db.indexes = list(self._staged_flags["indexes"])
        self._db.commits += 1

    def rollback(self) -> None:
        self._staged_rows = deepcopy(self._db.rows)
        self._staged_state = deepcopy(self._db.state)
        self._db.rollbacks += 1

    def close(self) -> None:
        self.closed = True


class _FakePgCursor:
    def __init__(self, conn: _FakePgConnection) -> None:
        self._conn = conn
        self._results: list[tuple[Any, ...]] = []
        self.rowcount = -1
        self.closed = False
        self._read_only = False

    def executemany(self, sql: str, seq_of_params: list[tuple[Any, ...]]) -> None:
        total = 0
        for params in seq_of_params:
            self.execute(sql, params)
            if self.rowcount >= 0:
                total += self.rowcount
        self.rowcount = total

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> None:
        norm = " ".join(sql.split())
        self._conn._db.executed_sql.append((norm, params))
        self._results = []
        self.rowcount = -1

        if norm == "SET TRANSACTION READ ONLY":
            self._read_only = True
            return

        if norm.startswith("CREATE SCHEMA IF NOT EXISTS ucp_perf"):
            self._conn._staged_flags["schema"] = True
            return
        if norm.startswith("CREATE TABLE IF NOT EXISTS ucp_perf.records_v1"):
            self._conn._staged_flags["records"] = True
            return
        if norm.startswith("CREATE TABLE IF NOT EXISTS ucp_perf.state_v1"):
            self._conn._staged_flags["state"] = True
            return
        if norm.startswith("CREATE INDEX IF NOT EXISTS"):
            self._conn._staged_flags["indexes"].append(norm)
            return

        if norm.startswith("INSERT INTO ucp_perf.records_v1"):
            assert not self._read_only
            assert "ON CONFLICT (event_id) DO NOTHING" in norm
            assert params is not None and len(params) == 17
            event_id = params[0]
            if self._conn._db.fail_on_event_id == event_id:
                raise RuntimeError("simulated database write error")
            if event_id in self._conn._staged_rows:
                self.rowcount = 0
                return
            cols = (
                "event_id", "request_id", "kind", "route", "candidate", "model", "channel",
                "role", "status", "http_status", "headers_ms", "first_content_ms",
                "total_ms", "output_tokens", "proxy_observed_tps", "observed_by", "recorded_at",
            )
            self._conn._staged_rows[event_id] = dict(zip(cols, params))
            self.rowcount = 1
            return

        if norm.startswith("INSERT INTO ucp_perf.state_v1"):
            assert not self._read_only
            assert params is not None
            if len(params) == 1:
                ts = params[0]
                if self._conn._staged_state is None:
                    self._conn._staged_state = {"singleton": True, "recording_since": ts, "last_pruned_at": None}
                else:
                    self._conn._staged_state["recording_since"] = min(self._conn._staged_state["recording_since"], ts)
            else:
                rec_since, pruned_at = params
                if self._conn._staged_state is None:
                    self._conn._staged_state = {"singleton": True, "recording_since": rec_since, "last_pruned_at": pruned_at}
                else:
                    self._conn._staged_state["last_pruned_at"] = pruned_at
            self.rowcount = 1
            return

        if norm.startswith("WITH expired AS"):
            assert not self._read_only
            assert "FOR UPDATE SKIP LOCKED" in norm
            assert params is not None
            cutoff, limit = params
            victims = sorted(
                (r for r in self._conn._staged_rows.values() if r["recorded_at"] < cutoff),
                key=lambda r: (r["recorded_at"], r["event_id"]),
            )[:limit]
            for v in victims:
                del self._conn._staged_rows[v["event_id"]]
            self.rowcount = len(victims)
            return

        if norm.startswith("WITH overflow AS"):
            assert not self._read_only
            assert "FOR UPDATE SKIP LOCKED" in norm
            assert params is not None
            offset, limit = params
            ordered = sorted(
                self._conn._staged_rows.values(),
                key=lambda r: (r["recorded_at"], r["event_id"]),
                reverse=True,
            )
            victims = ordered[offset : offset + limit]
            for v in victims:
                del self._conn._staged_rows[v["event_id"]]
            self.rowcount = len(victims)
            return

        if norm.startswith("SELECT "):
            m = re.match(r"^SELECT ([a-z_]+), role, kind,", norm)
            assert m is not None
            group_col = m.group(1)
            assert params is not None
            if "WHERE recorded_at >= %s" in norm:
                since_epoch, limit = params
                filtered = [r for r in self._conn._staged_rows.values() if r["recorded_at"] >= since_epoch]
            else:
                (limit,) = params
                filtered = list(self._conn._staged_rows.values())

            buckets: dict[tuple[Any, str, str], list[dict[str, Any]]] = {}
            for r in filtered:
                buckets.setdefault((r[group_col], r["role"], r["kind"]), []).append(r)

            rows_out: list[tuple[Any, ...]] = []
            for (gval, role, kind), items in buckets.items():
                def _avg(field: str) -> float | None:
                    vals = [x[field] for x in items if x[field] is not None]
                    return (sum(vals) / len(vals)) if vals else None

                rows_out.append((
                    gval,
                    role,
                    kind,
                    len(items),
                    sum(1 for x in items if x["status"] == "success"),
                    sum(1 for x in items if x["status"] == "error"),
                    sum(1 for x in items if x["status"] == "cancelled"),
                    sum(1 for x in items if x["status"] == "partial"),
                    _avg("headers_ms"),
                    _avg("first_content_ms"),
                    _avg("total_ms"),
                    _avg("proxy_observed_tps"),
                    max(x["recorded_at"] for x in items),
                ))
            rows_out.sort(key=lambda r: r[3], reverse=True)
            self._results = rows_out[:limit]
            return

        raise AssertionError(f"Unexpected SQL executed: {norm}")

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._results)

    def close(self) -> None:
        self.closed = True


def _sample_event(
    event_id: str,
    *,
    route: str = "primary",
    status: str = "success",
    recorded_at: float = 1_700_000_000.0,
    total_ms: float = 120.0,
) -> PerfEvent:
    return PerfEvent(
        event_id=event_id,
        request_id=f"req-{event_id}",
        kind="request",
        route=route,
        candidate="cand-a",
        model="claude-sonnet-4-5",
        channel="ch-1",
        role="primary",
        status=status,
        http_status=200 if status == "success" else 503,
        headers_ms=25.0,
        first_content_ms=50.0,
        total_ms=total_ms,
        output_tokens=64,
        proxy_observed_tps=40.0,
        recorded_at=recorded_at,
    )










# ---------------------------------------------------------------------------
# 6. Adversarial-Review Fixes: Live E2E Translation, Hardening, and Edge Cases
# ---------------------------------------------------------------------------


class _ParityStubTransport:
    """In-memory UpstreamTransport capturing prepared ProviderRequests for E2E executor tests."""

    def __init__(self, *replies: UpstreamResponse) -> None:
        self.calls: list[ProviderRequest] = []
        self._replies = iter(replies)

    async def send_json(self, req: ProviderRequest, timeout: float | None) -> UpstreamResponse:
        self.calls.append(req)
        return next(self._replies)

    async def send_stream(self, req: ProviderRequest, timeout: float | None) -> UpstreamResponse:
        self.calls.append(req)
        return next(self._replies)


def _parse_anthropic_sse(raw: bytes) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for frame in raw.decode("utf-8").split("\n\n"):
        if not frame.strip():
            continue
        data_lines = [line[len("data:"):].strip() for line in frame.splitlines() if line.startswith("data:")]
        if data_lines:
            events.append(json.loads("\n".join(data_lines)))
    return events


def _route_once(tmp_path: Path, candidates: list[CandidateSpec], transport: Any, payload: dict, *,
                stream: bool = False) -> Any:
    routes_file = tmp_path / f"routes-{len(list(tmp_path.iterdir()))}.json"
    routes_file.write_text(GatewayConfig(routes={"multi": RouteSpec(name="multi", candidates=candidates)}).model_dump_json())
    loader = GatewayConfigLoader(routes_file)
    telemetry = BoundedTelemetrySink()
    runner = RouteRunner(config_loader=loader, executor=GatewayExecutor(registry=build_default_provider_registry()),
                         transport=transport, telemetry=telemetry)
    inbound = InboundRequest(path="/v1/messages", payload=payload, headers={}, body_bytes=10, client_model="multi",
                             routing_model="multi", stream=stream)

    async def run() -> tuple[Any, bytes]:
        outcome = await runner.run(inbound)
        raw = b"".join([chunk async for chunk in outcome.stream]) if outcome.stream is not None else b""
        return outcome, raw

    outcome, raw = asyncio.run(run())
    telemetry.flush()
    return outcome, raw, runner, telemetry


def test_c1_live_executor_bidirectional_json_translation_all_dialects(tmp_path: Path) -> None:
    """C1: the route runner translates JSON answers across chat, responses and gemini upstreams."""
    prompt = {"model": "multi", "system": "Be exact.", "messages": [{"role": "user", "content": "Say hello."}],
              "max_tokens": 128}
    cand_chat = CandidateSpec(id="c-chat", provider="openai", wire_dialect="openai_chat", model="gpt-5",
                              base_url="https://oai.example.invalid")
    t_chat = _ParityStubTransport(UpstreamResponse(200, {}, json.dumps({
        "id": "chatcmpl-live", "model": "gpt-5",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hello from Chat!"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7}}).encode()))
    outcome, _, _, telemetry = _route_once(tmp_path, [cand_chat], t_chat, prompt)
    assert t_chat.calls[0].dialect == "openai" and t_chat.calls[0].url == "https://oai.example.invalid/v1/chat/completions"
    assert outcome.body["content"] == [{"type": "text", "text": "Hello from Chat!"}] and outcome.body["stop_reason"] == "end_turn"
    assert telemetry.stats()["accepted_count"] >= 1

    cand_resp = CandidateSpec(id="c-resp", provider="openai", wire_dialect="openai_responses", model="o4-mini",
                              base_url="https://oai.example.invalid")
    ok_resp = UpstreamResponse(200, {}, json.dumps({
        "id": "resp-live", "model": "o4-mini", "status": "completed", "error": None,
        "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Hello from Responses!"}]}],
        "usage": {"input_tokens": 9, "output_tokens": 6}}).encode())
    outcome, _, _, _ = _route_once(tmp_path, [cand_resp], _ParityStubTransport(ok_resp), prompt)
    assert outcome.body["content"] == [{"type": "text", "text": "Hello from Responses!"}]
    failed = UpstreamResponse(200, {}, json.dumps({"id": "resp-fail", "status": "failed", "error": None, "output": []}).encode())
    outcome, _, _, _ = _route_once(tmp_path, [cand_resp], _ParityStubTransport(failed), prompt)
    assert outcome.status == 502 and outcome.kind == "exhausted"

    cand_gem = CandidateSpec(id="c-gem", provider="aistudio", wire_dialect="gemini", model="gemini-2.5-pro",
                             base_url="https://gem.example.invalid")
    t_gem = _ParityStubTransport(UpstreamResponse(200, {}, json.dumps({
        "responseId": "gem-live", "modelVersion": "gemini-2.5-pro",
        "candidates": [{"content": {"role": "model", "parts": [
            {"text": "hidden thought", "thought": True, "thoughtSignature": "sig-live-gem"}, {"text": "Hello from Gemini!"}]},
            "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 5, "thoughtsTokenCount": 8}}).encode()))
    outcome, _, _, _ = _route_once(tmp_path, [cand_gem], t_gem, prompt)
    assert t_gem.calls[0].dialect == "gemini"
    assert t_gem.calls[0].url == "https://gem.example.invalid/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse"
    assert outcome.body["content"] == [
        {"type": "thinking", "thinking": "hidden thought", "signature": "sig-live-gem"},
        {"type": "text", "text": "Hello from Gemini!"},
    ]
    assert outcome.body["usage"]["output_tokens"] == 13


def test_c1_live_executor_bidirectional_sse_streaming_all_dialects(tmp_path: Path) -> None:
    """C1: the route runner relays translated SSE for chat, responses and gemini, failing over before commit."""
    prompt = {"model": "multi", "messages": [{"role": "user", "content": "Hi"}], "stream": True, "max_tokens": 8}

    async def chat_stream() -> AsyncIterator[bytes]:
        yield b'data: {"id":"c1","model":"gpt-5","choices":[{"index":0,"delta":{"reasoning_content":"think"},"finish_reason":null}]}\n\n'
        yield b'data: {"id":"c1","model":"gpt-5","choices":[{"index":0,"delta":{"content":"Hi Chat"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":4}}\n\n'
        yield b"data: [DONE]\n\n"

    cand_chat = CandidateSpec(id="sc", provider="openai", wire_dialect="openai_chat", model="gpt-5", base_url="https://oai.example.invalid")
    t_chat = _ParityStubTransport(UpstreamResponse(200, {}, stream=chat_stream()))
    _, raw_chat, _, _ = _route_once(tmp_path, [cand_chat], t_chat, prompt, stream=True)
    assert t_chat.calls[0].body["stream_options"] == {"include_usage": True}
    ev_chat = _parse_anthropic_sse(raw_chat)
    assert ev_chat[0]["type"] == "message_start" and ev_chat[-1]["type"] == "message_stop"
    assert any(e.get("type") == "content_block_delta" and e["delta"] == {"type": "text_delta", "text": "Hi Chat"} for e in ev_chat)

    async def resp_stream() -> AsyncIterator[bytes]:
        yield b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"Hi Resp"}\n\n'
        yield b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"r1","model":"o4-mini","status":"completed","usage":{"input_tokens":8,"output_tokens":5}}}\n\n'

    cand_resp = CandidateSpec(id="sr", provider="openai", wire_dialect="openai_responses", model="o4-mini", base_url="https://oai.example.invalid")
    _, raw_resp, _, _ = _route_once(tmp_path, [cand_resp], _ParityStubTransport(UpstreamResponse(200, {}, stream=resp_stream())),
                                    prompt, stream=True)
    ev_resp = _parse_anthropic_sse(raw_resp)
    assert ev_resp[-1]["type"] == "message_stop"
    assert any(e.get("type") == "content_block_delta" and e["delta"] == {"type": "text_delta", "text": "Hi Resp"} for e in ev_resp)

    async def gem_err_stream() -> AsyncIterator[bytes]:
        yield b'data: {"error":{"code":503,"status":"UNAVAILABLE","message":"busy"}}\n\n'

    async def gem_ok_stream() -> AsyncIterator[bytes]:
        yield b'data: {"responseId":"g1","modelVersion":"gemini-2.5-pro","candidates":[{"content":{"parts":[{"text":"secret","thought":true,"thoughtSignature":"sig-sse-1"}]}}]}\n\n'
        yield b'data: {"candidates":[{"content":{"parts":[{"text":"Hi Gem"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":7,"candidatesTokenCount":3,"thoughtsTokenCount":6}}\n\n'

    cand_g1 = CandidateSpec(id="g1", provider="aistudio", wire_dialect="gemini", model="gemini-2.5-pro", base_url="https://g1.example.invalid")
    cand_g2 = CandidateSpec(id="g2", provider="aistudio", wire_dialect="gemini", model="gemini-2.5-pro", base_url="https://g2.example.invalid")
    t_gem = _ParityStubTransport(UpstreamResponse(200, {}, stream=gem_err_stream()), UpstreamResponse(200, {}, stream=gem_ok_stream()))
    _, raw_gem, runner, _ = _route_once(tmp_path, [cand_g1, cand_g2], t_gem, prompt, stream=True)
    assert [c.candidate_id for c in t_gem.calls] == ["g1", "g2"]
    ev_gem = _parse_anthropic_sse(raw_gem)
    assert ev_gem[-1]["type"] == "message_stop"
    assert any(e.get("type") == "content_block_delta" and e["delta"] == {"type": "text_delta", "text": "Hi Gem"} for e in ev_gem)
    assert "g1" in runner.health.cooldowns()


def test_c1_build_runtime_app_wires_default_provider_registry(tmp_path: Path) -> None:
    routes_file = tmp_path / "routes.json"
    cfg = GatewayConfig(
        routes={
            "demo": RouteSpec(
                name="demo",
                candidates=[
                    CandidateSpec(
                        id="c1",
                        provider="openai",
                        wire_dialect="openai_chat",
                        model="gpt-5",
                        base_url="https://api.example.invalid",
                    )
                ],
            )
        }
    )
    routes_file.write_text(cfg.model_dump_json(), encoding="utf-8")
    app = build_runtime_app(routes_file, credential_broker=CredentialBroker(env={}), admin_token_env=None)
    cand = cfg.routes["demo"].candidates[0]
    assert isinstance(app.state.executor._registry.resolve_adapter(cand), OpenAIChatAdapter)




def test_c3_openai_chat_sse_split_id_name_and_interleaved_tool_slots() -> None:
    """C3: Split id/name chunks and interleaved multi-tool deltas never emit empty name or delta-after-stop."""
    translator = OpenAIChatSseToAnthropic(model="gpt-5")
    events: list[dict[str, Any]] = []

    # Chunk 1: slot 0 id only; Chunk 2: slot 0 name only; Chunk 3: slot 1 + slot 0 interleaved; Chunk 4: slot 1 args.
    events.extend(translator.feed_event({
        "id": "c-multi",
        "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_A", "type": "function", "function": {"name": ""}}]}, "finish_reason": None}],
    }))
    events.extend(translator.feed_event({
        "id": "c-multi",
        "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"name": "get_weather"}}]}, "finish_reason": None}],
    }))
    events.extend(translator.feed_event({
        "id": "c-multi",
        "choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 1, "id": "call_B", "type": "function", "function": {"name": "get_time", "arguments": '{"tz":'}},
            {"index": 0, "function": {"arguments": '{"city":"Tokyo"}'}},
        ]}, "finish_reason": None}],
    }))
    events.extend(translator.feed_event({
        "id": "c-multi",
        "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 1, "function": {"arguments": '"UTC"}'}}]}, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 15, "completion_tokens": 22, "prompt_tokens_details": {"cached_tokens": 5}},
    }))
    events.extend(translator.finish())

    # Assert strict Anthropic block lifecycle invariant: no delta ever targets a closed block index.
    open_block: int | None = None
    closed_blocks: set[int] = set()
    reconstructed: dict[int, dict[str, Any]] = {}
    for ev in events:
        t = ev["type"]
        if t == "content_block_start":
            idx = ev["index"]
            assert open_block is None
            assert idx not in closed_blocks
            open_block = idx
            reconstructed[idx] = {"block": ev["content_block"], "json": ""}
        elif t == "content_block_delta":
            idx = ev["index"]
            assert idx == open_block
            assert idx not in closed_blocks
            if ev["delta"]["type"] == "input_json_delta":
                reconstructed[idx]["json"] += ev["delta"]["partial_json"]
        elif t == "content_block_stop":
            idx = ev["index"]
            assert idx == open_block
            closed_blocks.add(idx)
            open_block = None

    assert open_block is None
    tools = [v for v in reconstructed.values() if v["block"]["type"] == "tool_use"]
    assert len(tools) == 2
    assert tools[0]["block"]["id"] == "call_A"
    assert tools[0]["block"]["name"] == "get_weather"
    assert json.loads(tools[0]["json"]) == {"city": "Tokyo"}
    assert tools[1]["block"]["id"] == "call_B"
    assert tools[1]["block"]["name"] == "get_time"
    assert json.loads(tools[1]["json"]) == {"tz": "UTC"}

    # M4: updated input_tokens and cache_read_input_tokens propagate into message_delta.usage.
    msg_delta = next(ev for ev in events if ev["type"] == "message_delta")
    assert msg_delta["usage"] == {"output_tokens": 22, "input_tokens": 10, "cache_read_input_tokens": 5}


def test_chat_codec_replays_late_arguments_only_in_new_blocks() -> None:
    """A closed Chat slot replays late chunks at sorted flush, never on its old index."""
    codec = OpenAIChatSseToAnthropic(model="test-model")
    packets = [
        {"tool_calls": [{"index": 2, "id": "invalid/source-id", "function": {"name": "look"}}]},
        {"tool_calls": [{"index": 2, "function": {"name": "up", "arguments": "{}"}}]},
        {"content": "between"},
        {"tool_calls": [
            {"index": 1, "id": "call_lower", "function": {"name": "second"}},
            {"index": 2, "function": {"arguments": '{"late":true}'}},
        ]},
    ]
    for i, delta in enumerate(packets):
        events = codec.feed_event({"choices": [{"delta": delta}]})
        if i in (0, 3):
            assert all(event["type"] != "content_block_start" for event in events)
        elif i == 1:
            first = events[0]["content_block"]
            assert first["id"] != "invalid/source-id" and first["name"] == "lookup"
        elif i == 2:
            assert events[0] == {"type": "content_block_stop", "index": 0}
    flush = codec.finish()
    assert flush[0] == {"type": "content_block_stop", "index": 1}
    assert flush[1]["content_block"]["id"] == "call_lower"
    assert flush[2] == {"type": "content_block_stop", "index": 2}
    assert flush[3] == {"type": "content_block_start", "index": 3, "content_block": first}
    assert flush[4] == {"type": "content_block_delta", "index": 3,
                        "delta": {"type": "input_json_delta", "partial_json": '{"late":true}'}}
    assert flush[5] == {"type": "content_block_stop", "index": 3}
    assert flush[-2]["delta"]["stop_reason"] == "tool_use"
    assert codec.finish() == []


def test_responses_codec_preserves_item_order_and_close_boundary() -> None:
    """Responses closes on item-done and flushes unseen slots in insertion order."""
    codec = OpenAIResponsesSseToAnthropic(model="test-model")
    item = {"type": "function_call", "id": "item-A", "call_id": "source/A", "name": "first"}
    initial = codec.feed_event({"type": "response.output_item.added", "item": item})
    assert initial[-1]["content_block"]["id"] == "source/A"
    for key, args in (("z", "{"), ("b", "[]"), ("z", "}")):
        assert codec.feed_event({
            "type": "response.function_call_arguments.delta", "item_id": key, "delta": args,
        }) == []
    assert codec.feed_event({"type": "response.output_item.done", "item": item}) == [
        {"type": "content_block_stop", "index": 0},
    ]
    assert codec.feed_event({
        "type": "response.function_call_arguments.delta", "item_id": "item-A", "delta": "ignore late",
    }) == []
    terminal = codec.feed_event({
        "type": "response.incomplete", "response": {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
    })
    assert [e["index"] for e in terminal if e["type"] == "content_block_start"] == [1, 2]
    assert [(e["index"], e["delta"]["partial_json"]) for e in terminal if e["type"] == "content_block_delta"] == [
        (1, "{"), (1, "}"), (2, "[]"),
    ]
    assert terminal[-2]["delta"]["stop_reason"] == "max_tokens"
    assert terminal[-1] == {"type": "message_stop"}
    assert codec.finish() == []


def test_request_codecs_keep_failed_tool_images_in_ordered_error_result() -> None:
    """Detach only successfully converted images without changing error text or field omissions."""
    bad = {"type": "image", "source": {"type": "url", "url": ""}}
    good = {"type": "image", "source": {"type": "url", "url": "https://img.example.invalid/a.png"}}
    payload = {
        "messages": [{"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": "t1", "is_error": True,
            "content": ["before", good, bad, {"type": "text", "text": "after"}],
        }]}],
        "max_tokens": 100_000, "temperature": 1, "top_p": 0.5, "stop_sequences": ["stop"], "stream": True,
    }
    expected = f"before\n{json.dumps(bad)}\nafter"
    responses = anthropic_to_openai_responses(payload, model="test-model")
    output, image = responses["input"]
    assert json.loads(output["output"]) == {"is_error": True, "content": expected}
    assert image["content"] == [{"type": "input_image", "image_url": good["source"]["url"]}]
    assert responses["max_output_tokens"] == 65_536
    assert responses["stream"] is True and {"stop", "stream_options"}.isdisjoint(responses)
    gemini = anthropic_to_gemini(payload, model="test-model")
    error, media = gemini["contents"][0]["parts"]
    assert error["functionResponse"]["response"] == {"error": expected}
    assert media == {"fileData": {"fileUri": good["source"]["url"]}}
    assert gemini["generationConfig"] == {
        "maxOutputTokens": 100_000, "temperature": 1.0, "topP": 0.5, "stopSequences": ["stop"],
    }
    assert {"stream", "stream_options", "model"}.isdisjoint(gemini)
    chat = anthropic_to_openai_chat(payload, model="test-model")
    assert chat["max_tokens"] == 65_536 and chat["stop"] == ["stop"]
    assert chat["stream_options"] == {"include_usage": True}


def test_h1_h2_images_tool_error_ordering_and_gemini_role_merging() -> None:
    """H1+H2: Image blocks, tool_result.is_error, OpenAI tool-before-user ordering, and Gemini turn merging."""
    img_base64 = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}}
    img_url = {"type": "image", "source": {"type": "url", "url": "https://img.example.invalid/a.png"}}

    # H2: user turn with text BEFORE tool_result MUST emit tool messages BEFORE user content in OpenAI Chat.
    payload = {
        "messages": [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "run", "input": {}}]},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "See error and screenshot:"},
                    img_base64,
                    img_url,
                    {"type": "tool_result", "tool_use_id": "t1", "content": "boom", "is_error": True},
                ],
            },
        ],
        "tool_choice": "any",
    }
    chat_req = anthropic_to_openai_chat(payload, model="gpt-5")
    assert chat_req["tool_choice"] == "required"
    assert [m["role"] for m in chat_req["messages"]] == ["assistant", "tool", "user"]
    assert chat_req["messages"][1]["content"] == "[tool error] boom"
    assert chat_req["messages"][2]["content"] == [
        {"type": "text", "text": "See error and screenshot:"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
        {"type": "image_url", "image_url": {"url": "https://img.example.invalid/a.png"}},
    ]

    # H1: OpenAI Responses input_image + is_error propagation.
    resp_req = anthropic_to_openai_responses(payload, model="o4-mini")
    assert resp_req["tool_choice"] == "required"
    user_msg = next(item for item in resp_req["input"] if item["type"] == "message" and item["role"] == "user")
    assert user_msg["content"] == [
        {"type": "input_text", "text": "See error and screenshot:"},
        {"type": "input_image", "image_url": "data:image/png;base64,iVBORw0KGgo="},
        {"type": "input_image", "image_url": "https://img.example.invalid/a.png"},
    ]
    tool_out = next(item for item in resp_req["input"] if item["type"] == "function_call_output")
    assert json.loads(tool_out["output"]) == {"is_error": True, "content": "boom"}

    # H1 + M5: Gemini inlineData, is_error -> {"error": ...}, consecutive same-role merging, toolConfig & schema strip.
    gem_payload = {
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "Turn 1"}, img_base64]},
            {"role": "assistant", "content": []},  # Empty assistant turn (e.g., stripped thinking-only turn)
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "name": "run", "content": "failed", "is_error": True},
                ],
            },
        ],
        "tools": [
            {
                "name": "run",
                "input_schema": {
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "nested": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {"x": {"type": "string"}},
                        }
                    },
                },
            }
        ],
        "tool_choice": {"type": "tool", "name": "run"},
    }
    gem_req = anthropic_to_gemini(gem_payload, model="gemini-2.5-pro")
    assert len(gem_req["contents"]) == 1
    assert gem_req["contents"][0]["role"] == "user"
    assert gem_req["contents"][0]["parts"] == [
        {"text": "Turn 1"},
        {"inlineData": {"mimeType": "image/png", "data": "iVBORw0KGgo="}},
        {"functionResponse": {"name": "run", "response": {"error": "failed"}}},
    ]
    assert gem_req["toolConfig"] == {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["run"]}}
    params = gem_req["tools"][0]["functionDeclarations"][0]["parameters"]
    assert "$schema" not in params and "additionalProperties" not in params
    assert "additionalProperties" not in params["properties"]["nested"]


def test_h3_h4_h5_m3_m4_m5_edge_cases(tmp_path: Path) -> None:
    """Verify H3 (Gemini SSE), H4 (Responses JSON/SSE), H5 (NaN/Inf), M3 (Gemini URL), M4 (tokens), M5 (refusal)."""
    # H3: GeminiSseToAnthropic preserves refusal stop_reason, thoughtSignature on non-thought part, skips empty thoughts.
    g_tr = GeminiSseToAnthropic(model="gemini-2.5-pro")
    e1 = g_tr.feed_event({"promptFeedback": {"blockReason": "SAFETY"}})
    e2 = g_tr.feed_event({"candidates": [{"content": {"parts": [{"text": "", "thought": True}]}}]})
    assert not any(ev["type"] == "content_block_start" for ev in e1 + e2)
    e3 = g_tr.feed_event({
        "candidates": [
            {
                "content": {"parts": [{"functionCall": {"name": "go", "args": {}}, "thoughtSignature": "sig-on-fc"}]},
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 6, "thoughtsTokenCount": 10},
    })
    e4 = g_tr.finish()
    all_g = e1 + e2 + e3 + e4
    assert any(ev.get("type") == "content_block_delta" and ev["delta"] == {"type": "signature_delta", "signature": "sig-on-fc"} for ev in all_g)
    msg_delta = next(ev for ev in all_g if ev["type"] == "message_delta")
    assert msg_delta["delta"]["stop_reason"] == "refusal"
    assert msg_delta["usage"]["output_tokens"] == 16

    # H4: openai_responses_to_anthropic rejects failed/cancelled without error, handles empty output_text, reads reasoning.content.
    for bad_status in ("failed", "cancelled"):
        with pytest.raises(UpstreamProtocolError):
            openai_responses_to_anthropic({"id": "r-bad", "status": bad_status, "error": None, "output": []}, model="o4-mini")

    decoded_r = openai_responses_to_anthropic(
        {
            "id": "r-ok",
            "status": "completed",
            "error": None,
            "output": [
                {"type": "reasoning", "summary": [], "content": [{"type": "reasoning_text", "text": "deep step"}]},
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": ""}]},
            ],
            "output_text": "fallback top-level text",
        },
        model="o4-mini",
    )
    assert decoded_r["content"] == [{"type": "thinking", "thinking": "deep step"}]
    decoded_r_fb = openai_responses_to_anthropic(
        {
            "id": "r-fb",
            "status": "completed",
            "error": None,
            "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": ""}]}],
            "output_text": "fallback top-level text",
        },
        model="o4-mini",
    )
    assert decoded_r_fb["content"] == [{"type": "text", "text": "fallback top-level text"}]

    # H4: OpenAIResponsesSseToAnthropic refusal, tool calls, and failure handling.
    r_tr = OpenAIResponsesSseToAnthropic(model="o4-mini")
    r_ev = (
        r_tr.feed_event({"type": "response.output_item.added", "item": {"type": "function_call", "id": "fc_1", "call_id": "call_9", "name": "lookup"}})
        + r_tr.feed_event({"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": '{"k":"v"}'})
        + r_tr.feed_event({"type": "response.output_item.done", "item": {"type": "function_call", "id": "fc_1"}})
        + r_tr.feed_event({"type": "response.completed", "response": {"id": "r9", "status": "completed", "usage": {"input_tokens": 5, "output_tokens": 3}}})
    )
    assert r_ev[-1]["type"] == "message_stop"
    assert next(ev for ev in r_ev if ev["type"] == "message_delta")["delta"]["stop_reason"] == "tool_use"

    r_tr_err = OpenAIResponsesSseToAnthropic(model="o4-mini")
    err_ev = r_tr_err.feed_event({"type": "response.failed", "response": {"error": {"code": "server_error", "message": "failed"}}})
    assert r_tr_err.has_error is True and err_ev[0]["type"] == "error" and r_tr_err.finish() == []

    # H5: codecs reject NaN/Inf on temperature/top_p, and app.py rejects NaN/Inf in request JSON.
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="finite"):
            anthropic_to_openai_chat({"messages": [], "temperature": bad}, model="gpt-5")
        with pytest.raises(ValueError, match="finite"):
            anthropic_to_openai_responses({"messages": [], "top_p": bad}, model="o4-mini")
        with pytest.raises(ValueError, match="finite"):
            anthropic_to_gemini({"messages": [], "temperature": bad}, model="gemini-2.5-pro")

    routes_file = tmp_path / "nan_routes.json"
    cfg = GatewayConfig(
        routes={"m": RouteSpec(name="m", candidates=[CandidateSpec(id="c1", provider="claude_native", model="c", base_url="https://api.example.invalid")])}
    )
    routes_file.write_text(cfg.model_dump_json(), encoding="utf-8")
    loader = GatewayConfigLoader(routes_file)
    app = create_gateway_app(
        loader,
        runner=RouteRunner(config_loader=loader, executor=GatewayExecutor(), transport=_ParityStubTransport()),
        barrier=AdmissionBarrier(),
        telemetry=BoundedTelemetrySink(),
    )

    async def check_nan_http() -> int:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway.test") as client:
            resp = await client.post("/v1/messages", content=b'{"model":"m","temperature":NaN,"messages":[]}', headers={"content-type": "application/json"})
            return resp.status_code

    assert asyncio.run(check_nan_http()) == 400

    # M3: _gemini_request_url handles models/ prefix, URL quoting, version regex, and action/alt=sse rewriting.
    assert _gemini_request_url("https://api.example.invalid/proxy-v10", "models/gemini-2.5-pro", stream=False) == (
        "https://api.example.invalid/proxy-v10/v1beta/models/gemini-2.5-pro:generateContent"
    )
    assert _gemini_request_url("https://api.example.invalid/v1beta/models/gemini-2.5-pro:generateContent?key=x", "gemini-2.5-pro", stream=True) == (
        "https://api.example.invalid/v1beta/models/gemini-2.5-pro:streamGenerateContent?key=x&alt=sse"
    )
    assert _gemini_request_url("https://api.example.invalid/v1/models/gemini-2.5-pro:streamGenerateContent?alt=sse&k=1", "gemini-2.5-pro", stream=False) == (
        "https://api.example.invalid/v1/models/gemini-2.5-pro:generateContent?k=1"
    )
    assert _gemini_request_url("https://api.example.invalid/v1", "gemini/weird?x=1", stream=False) == (
        "https://api.example.invalid/v1/models/gemini%2Fweird%3Fx%3D1:generateContent"
    )

    # M5: openai_chat_to_anthropic emits both text and refusal when both are present.
    both = openai_chat_to_anthropic(
        {"choices": [{"message": {"content": "Partial.", "refusal": "Blocked."}, "finish_reason": "stop"}]},
        model="gpt-5",
    )
    assert both["content"] == [{"type": "text", "text": "Partial."}, {"type": "text", "text": "Blocked."}]
    assert both["stop_reason"] == "refusal"


def test_h6_telemetry_close_drains_and_rejects_late_enqueues_safely() -> None:
    """H6: BoundedTelemetrySink.close() drains pending events, shuts down worker pool, and rejects late enqueues."""
    delivered: list[str] = []
    release = threading.Event()
    started = threading.Event()

    def slow_cb(batch: list[PerfEvent]) -> None:
        started.set()
        release.wait(timeout=2.0)
        delivered.extend(ev.event_id for ev in batch)

    sink = BoundedTelemetrySink(batch_callback=slow_cb)
    assert sink.enqueue(_sample_event("c-ev-1")) is True
    assert started.wait(timeout=2.0)
    release.set()
    assert sink.close(timeout=5.0) is True
    assert delivered == ["c-ev-1"]

    # Late enqueue after close() MUST NOT raise RuntimeError from submitting to a shut-down executor.
    assert sink.enqueue(_sample_event("c-ev-late")) is False
    assert sink.dropped_count == 1
    assert sink.close(timeout=1.0) is True
