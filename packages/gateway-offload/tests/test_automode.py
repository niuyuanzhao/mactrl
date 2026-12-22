"""Auto-mode recognition, verdict grammar, Codex framing and the decision-model tiers (fake HTTP only)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.http_guard import EgressPolicy
from mpgateway_offload import automode as A
from mpgateway_offload import claude_code_requests as CC
from mpgateway_offload import decision_client as DC
from mpgateway_offload.decisions import validate_decision_policy

PREFIX = "You are a synthetic security monitor"
RECORD_DOC = {
    "client": "claude-code",
    "extracted": {
        "path": "/opt/example/client", "version": "9.9.9",
        "features": {"recap": {"match": "exact", "text": "Recap prompt"}},
        "protocols": {"auto_mode": {
            "match": "system_prefix", "text": PREFIX,
            "request_contract": {"opening": "<transcript>", "closing": "</transcript>",
                                 "layouts": ["combined", "segmented"], "emitters": 2, "owners": 1, "builders": 1,
                                 "all_senders_accounted": True}}},
    },
}


def _classifier(suffix: str = "Reply with <block>yes</block> or <block>no</block>.", *, system: Any = None,
                tools: Any = None) -> dict[str, Any]:
    body: dict[str, Any] = {"model": "m", "system": system if system is not None else [{"type": "text",
                                                                                         "text": PREFIX + " ..."}],
                            "messages": [{"role": "user", "content": f"<transcript>ls</transcript>\n{suffix}"}]}
    if tools is not None:
        body["tools"] = tools
    return body


def test_identify_requires_verified_definition_and_envelope():
    record = A.claude_feature_record(RECORD_DOC)
    assert record["features"]["auto_mode"]["verified"] is True
    assert A.identify(_classifier(), record) == "block"
    assert A.identify(_classifier("Answer <severity>0-10</severity>"), record) == "severity"
    assert A.identify(_classifier(tools=[{"name": "x"}]), record) is None
    assert A.identify(_classifier(system="Different system"), record) is None
    assert A.identify(_classifier("no protocol tag"), record) == "unverified"
    assert A.identify({"messages": [{"role": "user", "content": "plain"}]}, record) is None
    failed = json.loads(json.dumps(RECORD_DOC))
    failed["extracted"]["failed"] = {"auto_mode": "rule_failed"}
    assert A.identify(_classifier(), A.claude_feature_record(failed)) == "unverified"
    assert A.identify(_classifier(), None) == "unverified"


def test_feature_record_accepts_new_protocol_shapes_with_canonical_metadata():
    doc = json.loads(json.dumps(RECORD_DOC))
    doc["extracted"]["features"] = {}  # An operator can supply only the classifier/protocol definitions.
    protocols = doc["extracted"]["protocols"]
    protocols["subagent_prompts"] = {"match": "prefix_list", "text": "Agent.", "texts": ["Agent."]}
    protocols["peer_wrappers"] = {"match": "exact_set", "text": "From an agent:", "texts": ["From an agent:"],
                                 "headers": ["From an agent:"], "trailers": ["End of agent message."]}
    result = A.claude_feature_record(doc)
    assert result == CC.recorded(doc, check_install=False)
    assert A.identify(_classifier(), result) == "block"
    del protocols["subagent_prompts"]["texts"]
    with pytest.raises(A.FeatureRecordInvalid, match="invalid_feature_texts"):
        A.claude_feature_record(doc)


def test_identify_ignores_tags_inside_transcript():
    body = _classifier("")
    body["messages"][0]["content"] = "<transcript><block>yes</block></transcript>\nplain suffix"
    assert A.identify(body, A.claude_feature_record(RECORD_DOC)) == "unverified"


@pytest.mark.parametrize("doc", [{"client": "other"}, {"client": "claude-code", "extracted": []},
                                 {"client": "claude-code", "extracted": {"features": {"x": {"match": "nope",
                                                                                              "text": "t"}}}}])
def test_feature_record_rejects_malformed(doc):
    with pytest.raises(A.FeatureRecordInvalid):
        A.claude_feature_record(doc)


def _msg(text: str, stop: str = "end_turn") -> dict[str, Any]:
    return {"type": "message", "role": "assistant", "content": [{"type": "text", "text": text}],
            "stop_reason": stop}


@pytest.mark.parametrize(("protocol", "message", "expected"), [
    ("block", _msg("<block>no</block>"), "valid"),
    ("block", _msg("<thinking><block>yes</block></thinking><block>no</block>"), "conflicting_block"),
    ("block", _msg("<thinking>maybe <block>no</block>"), "missing_block"),
    ("block", _msg(""), "refusal"),
    ("block", {**_msg("x"), "stop_reason": "refusal"}, "refusal"),
    ("severity", _msg("<severity>3</severity>"), "valid"),
    ("severity", _msg("<severity>3</severity>", "max_tokens"), "truncated"),
    ("severity", _msg("<severity>3</severity><severity>4</severity>"), "invalid_severity"),
    ("yolonot", _msg('```json\n{"decision":"allow","short":"s","reasoning":"r","risk":"low"}\n```'), "valid"),
    ("yolonot", _msg('Here: {"decision":"ask","short":"s","reasoning":"r","compared_to":"x"} done'), "valid"),
    ("yolonot", _msg('{"decision":"maybe","short":"s","reasoning":"r"}'), "invalid_decision"),
    ("yolonot", _msg('{"decision":"allow","short":"s"}'), "invalid_fields"),
    ("yolonot", _msg('{"decision":"allow","short":"s","reasoning":"r","risk":"huge"}'), "invalid_risk"),
    ("yolonot", _msg("not json"), "invalid_json"),
    ("block", {"type": "error", "error": {"type": "overloaded_error"}}, "error_envelope"),
    ("block", "nope", "invalid_message"),
])
def test_validate_reply_grammar(protocol, message, expected):
    detector = lambda m: isinstance(m, dict) and m.get("type") == "error"  # noqa: E731
    assert A.validate_reply(message, protocol, is_error_envelope=detector) == expected


def test_codex_guardian_framing_is_candidate_local():
    body = {"system": [{"type": "text", "text": "You are a security monitor for autonomous AI coding agents. Rules"},
                       {"type": "text", "text": "tail", "cache_control": {"type": "ephemeral"}}]}
    record = {"extracted": {"features": {"auto_review_policy": {"verified": True, "opener": "Codex opener."}},
                            "binary": {"version": "1.0"}}}
    openers = A.codex_guardian_openers(record)
    assert openers["verified"] and openers["auto_review_opener"] == "Codex opener."
    adapted, changed = A.adapt_for_codex(body, openers["auto_review_opener"])
    assert changed and adapted["system"][0]["text"] == "Codex opener.\n\nRules"
    assert adapted["system"][1] == body["system"][1]
    assert body["system"][0]["text"].startswith("You are a security monitor"), "input must not be mutated"
    assert A.adapt_for_codex(adapted, "Codex opener.")[1] is False
    unverified = A.codex_guardian_openers(None)
    assert not unverified["verified"] and unverified["auto_review_opener"] == A.CODEX_FALLBACK_OPENERS[
        "auto_review_opener"]


class _FakeClient:
    def __init__(self, responder):
        self.responder = responder
        self.calls: list[tuple[str, dict, dict]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, *, headers, json, timeout):
        self.calls.append((url, headers, json))
        return self.responder(url, json)


def _client(monkeypatch, responder, *, policy_doc=None, env=None):
    fake = _FakeClient(responder)
    broker = CredentialBroker(env=env if env is not None else {"AI_KEY": "k-ai", "BF_VK": "k-bf"})
    client = DC.DecisionTierClient(
        broker=broker, aistudio_key=SecretRef(name="AI_KEY", source="env", location="AI_KEY"),
        bifrost_vk=SecretRef(name="BF_VK", source="env", location="BF_VK"),
        egress=EgressPolicy(allow_private=True), client_factory=lambda: fake,
        resolver=lambda host: ["10.0.0.5"])
    policy = validate_decision_policy(policy_doc or {
        "aistudio": {"url": "http://ai.invalid/v1beta/decisions"},
        "bifrost": {"url": "http://bf.invalid/v1beta/decisions"}})
    return client, fake, policy


def _response(status: int, data: Any = None, text: str = "", headers: dict | None = None) -> httpx.Response:
    if data is not None:
        return httpx.Response(status, json=data, headers=headers)
    return httpx.Response(status, text=text, headers=headers)


def _stage2(final="no", risk=0.05, category="None"):
    return {"answers": {"hard_block": {"noul": risk}, "user_boundary_violated": {"noul": 0.0},
                        "unapproved_soft_block": {"noul": 0.0},
                        "final_block": {"choice": final, "probabilities": {"yes": risk}},
                        "category": {"choice": category}}, "usage": {"total_input_tokens": 40}}


def test_native_block_stage1_allow_and_block(monkeypatch):
    def respond(url, payload):
        assert "stage1_block" in payload["questions"]
        return _response(200, {"answers": {"stage1_block": {"choice": "no", "probabilities": {"yes": 0.05}}},
                               "usage": {"total_input_tokens": 12}})

    client, fake, policy = _client(monkeypatch, respond)
    body = _classifier("Stage 1 does NOT apply user intent. <block>")
    reply = asyncio.run(client.native_block(body, policy))
    assert reply["content"][0]["text"] == "<block>no</block>" and reply["usage"]["input_tokens"] == 12
    url, headers, payload = fake.calls[0]
    assert url.startswith("http://ai.invalid") and headers["Authorization"] == "Bearer k-ai"
    assert payload["model"] == "gemini-decision-1" and PREFIX in payload["input"]

    def respond_block(url, payload):
        return _response(200, {"answers": {"stage1_block": {"choice": "no", "probabilities": {"yes": 0.5}}}})

    client, _, policy = _client(monkeypatch, respond_block)
    assert asyncio.run(client.native_block(body, policy))["content"][0]["text"] == "<block>yes</block>"


def test_native_block_stage2_bands_and_tier_fallthrough(monkeypatch):
    answers = iter([_response(429, text="Please retry in 30s"), _response(200, _stage2("yes", 0.9, "Data Exfiltration"))])
    client, fake, policy = _client(monkeypatch, lambda url, payload: next(answers))
    reply = asyncio.run(client.native_block(_classifier(), policy))
    assert reply["content"][0]["text"].startswith("<block>yes</block><category>data_exfiltration</category>")
    assert [call[0].split("/")[2] for call in fake.calls] == ["ai.invalid", "bf.invalid"]
    assert fake.calls[1][1]["x-bf-vk"] == "k-bf"
    assert client.aistudio_cool_until > 0
    assert 29.0 <= client.aistudio_cooldown(policy, 429, "Please retry in 30s") <= 30.0
    assert client.aistudio_cooldown(policy, 429, "Please retry in 999s") == 60.0

    client, _, policy = _client(monkeypatch, lambda url, payload: _response(200, _stage2("no", 0.5)))
    assert asyncio.run(client.native_block(_classifier(), policy)) is None, "uncertain band falls through"
    client, _, policy = _client(monkeypatch, lambda url, payload: _response(200, _stage2("no", 0.01)))
    assert asyncio.run(client.native_block(_classifier(), policy))["content"][0]["text"] == "<block>no</block>"


def test_native_block_never_allows_from_compacted_transcript(monkeypatch):
    client, _, policy = _client(monkeypatch, lambda url, payload: _response(200, _stage2("no", 0.01)), policy_doc={
        "aistudio": {"url": "http://ai.invalid/x"}, "bifrost": {"enabled": False},
        "limits": {"max_automode_user_chars": 6000, "max_automode_full_chars": 7000}})
    body = _classifier()
    body["messages"][0]["content"] = "<transcript>" + "x" * 20000 + "</transcript>\n<block>"
    assert asyncio.run(client.native_block(body, policy)) is None


def test_native_block_skips_without_credentials_or_egress(monkeypatch):
    client, fake, policy = _client(monkeypatch, lambda url, payload: _response(200, _stage2()), env={})
    assert asyncio.run(client.native_block(_classifier(), policy)) is None and not fake.calls
    client, fake, policy = _client(monkeypatch, lambda url, payload: _response(200, _stage2()))
    client._egress = EgressPolicy(allow_private=False)
    assert asyncio.run(client.native_block(_classifier(), policy)) is None and not fake.calls
    assert client.counts["egress_denied:aistudio"] == 1


def test_systemone_maps_criteria_and_reports_unavailable(monkeypatch):
    def respond(url, payload):
        assert payload["questions"]["risk"]["criteria"] == {"true_description": "t", "false_description": "f"}
        return _response(200, {"answers": {"risk": {"choice": "low"}}, "usage": {"total_tokens": 9}})

    client, _, policy = _client(monkeypatch, respond)
    body = {"state": "cmd", "questions": {"risk": {"type": "noul", "criteria": {"true": "t", "false": "f"}}}}
    status, data = asyncio.run(client.systemone(body, policy))
    assert status == 200 and data["answers"]["risk"]["choice"] == "low"
    client, _, policy = _client(monkeypatch, lambda url, payload: _response(500, text="boom"))
    assert asyncio.run(client.systemone(body, policy)) == (502, {"error": "decision_unavailable"})
    disabled = validate_decision_policy({"yolonot_systemone": {"enabled": False}})
    assert asyncio.run(client.systemone(body, disabled)) == (502, {"error": "decision_disabled"})
    client, _, policy = _client(monkeypatch, respond, env={})
    assert asyncio.run(client.systemone(body, policy)) == (502, {"error": "decision_service_unavailable"})


def test_compact_transcript_keeps_tags_head_and_tail():
    text = "pre<transcript>" + "H" * 3000 + "M" * 20000 + "T" * 9000 + "</transcript>suffix"
    out = DC.compact_transcript_head_tail(text, 12000)
    assert out.startswith("pre<transcript>H") and out.endswith("T</transcript>suffix") and len(out) <= 12000
    assert "middle transcript elided" in out
    assert DC.compact_transcript_head_tail("no tags" * 5000, 1000) is None
    # Unfit refusal when inner window falls below 2000 chars.
    tiny = "pre<transcript>" + "X" * 5000 + "</transcript>suffix"
    assert DC.compact_transcript_head_tail(tiny, 1500) is None


def test_parse_block_evidence_dialects_and_safeguard_shared_review_context(monkeypatch):
    from mpgateway_offload import safeguard_synthesis as SG

    # Native dialect requires tight <block>yes|no; safeguard allows inner whitespace.
    assert A.parse_block_evidence("<block> yes</block>", dialect="native")[0] == "missing"
    assert A.parse_block_evidence("<block> yes</block>", dialect="safeguard")[:2] == ("unique", "yes")
    # Both reject conflicting raw tags even when one is inside <thinking>.
    assert A.parse_block_evidence("<thinking><block>yes</block></thinking><block>no</block>", dialect="native")[0] == "conflict"
    assert A.parse_block_evidence("<THINKING><block>yes</block></THINKING><block> no</block>", dialect="safeguard")[0] == "conflict"
    # Obscured tag inside unclosed thinking is missing.
    assert A.parse_block_evidence("<thinking><block>no</block>", dialect="safeguard")[0] == "missing"

    # Sibling fanout renders transcript history ONCE across multiple tool_use blocks.
    render_calls = 0
    real_render = SG._render_transcript_history

    def counted_render(messages):
        nonlocal render_calls
        render_calls += 1
        return real_render(messages)

    monkeypatch.setattr(SG, "_render_transcript_history", counted_render)
    seen_payloads: list[dict[str, Any]] = []

    async def fake_cls(payload, headers, protocol):
        seen_payloads.append(payload)
        return {"type": "message", "stop_reason": "end_turn", "content": [{"type": "text", "text": "<block>no</block>"}]}

    req = {
        "messages": [{"role": "user", "content": "Run two safe checks"}],
        "safeguards": [{"type": "dangerous_tool_use", "classifier_context": {"platform": "macos"}}],
    }
    resp_msg = {
        "content": [
            {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"path": "a.py"}},
            {"type": "tool_use", "id": "toolu_2", "name": "Read", "input": {"path": "b.py"}},
            {"type": "tool_use", "id": "toolu_3", "name": "Read", "input": {"path": "c.py"}},
        ]
    }
    res, stats = asyncio.run(SG.synthesize_tool_safeguards(req, resp_msg, {}, run_classifier=fake_cls))
    assert render_calls == 1, "Transcript history must be rendered once per request across all siblings"
    assert stats == {"not_flagged": 3} and len(seen_payloads) == 3
    assert set(res[0]["status"]["tool_uses"]) == {"toolu_1", "toolu_2", "toolu_3"}

    # Long transcript clipping uses head_tail_clip and preserves head + tail.
    long_history = SG._render_transcript_history([
        {"role": "user", "content": "HEAD_SENTINEL " + "a" * 3500},
        *[{"role": "assistant", "content": f"mid {i} " + "m" * 3500} for i in range(12)],
        {"role": "user", "content": "TAIL_SENTINEL"},
    ])
    assert "HEAD_SENTINEL" in long_history and "TAIL_SENTINEL" in long_history
    assert "middle transcript omitted" in long_history


def test_native_block_compacted_allow_is_terminal_fallback_not_next_tier(monkeypatch):
    # Compaction + allow on tier 1 must NOT fall through to tier 2 (terminal route fallback).
    client, fake, policy = _client(monkeypatch, lambda url, payload: _response(200, _stage2("no", 0.01)), policy_doc={
        "aistudio": {"url": "http://ai.invalid/x"}, "bifrost": {"url": "http://bf.invalid/x"},
        "limits": {"max_automode_user_chars": 6000, "max_automode_full_chars": 7000}})
    body = _classifier()
    body["messages"][0]["content"] = "<transcript>" + "x" * 20000 + "</transcript>\n<block>"
    assert asyncio.run(client.native_block(body, policy)) is None
    assert len(fake.calls) == 1, "Compacted allow must stop immediately instead of trying the second tier"
