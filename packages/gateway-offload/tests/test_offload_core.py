"""Unit tests for offload_eval, offload_turn and offload_policy (wire validation, elision, guards, verdicts)."""

from __future__ import annotations

import copy
import json

import pytest

from mpgateway_offload import offload_eval as E
from mpgateway_offload import offload_policy as P
from mpgateway_offload import offload_turn as T


def _request(text: str = "Report the recorded progress.", **over: object) -> dict:
    body: dict = {
        "model": "reasoning",
        "max_tokens": 32000,
        "system": [{"type": "text", "text": "Never touch production services."}],
        "messages": [
            {"role": "user", "content": "Baseline recorded: 148 tests green, 56 mutants killed."},
            {"role": "assistant", "content": "Recorded."},
            {"role": "user", "content": text},
        ],
        "tools": [
            {"name": "Bash", "description": "Run a shell command", "input_schema": {
                "type": "object", "properties": {"command": {"type": "string"}}}}
        ],
    }
    body.update(over)
    return body


def _verdict(**over: object) -> dict:
    v: dict = {
        "decision": "offload",
        "category": "known_information",
        "needs": {k: False for k in P.NEEDS},
        "current_task": {
            "kind": "user_message",
            "input_refs": ["/messages/2/content"],
            "objective": "Report recorded facts",
            "anchor": {"ref": "/messages/2/content", "quote": "Report the recorded progress."},
            "must_do": ["Report only recorded progress"],
            "not_required": [],
            "known_state": [],
        },
        "evidence": ["/messages/2/content"],
        "constraints": ["/system"],
        "recited": [{"claim": "148 tests green", "ref": "/messages/0/content",
                     "quote": "148 tests green, 56 mutants killed"}],
        "new_decision_required": False,
        "unresolved": [],
        "reason": "Restatement of recorded facts only.",
    }
    v.update(over)
    return v


def _reply(obj: object, *, stop_reason: str = "end_turn") -> dict:
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    return {"type": "message", "role": "assistant", "stop_reason": stop_reason,
            "content": [{"type": "text", "text": text}]}


# -- offload_eval -----------------------------------------------------------------------
def test_strict_json_rejects_duplicate_keys_and_nonfinite() -> None:
    with pytest.raises(E.Invalid):
        E.loads('{"a": 1, "a": 2}')
    with pytest.raises(E.Invalid):
        E.loads('{"a": NaN}')
    assert E.loads('{"a": 1}') == {"a": 1}


def test_unsupported_blocks_and_media_hiding_attachments() -> None:
    req = _request()
    req["messages"].append({
        "role": "assistant",
        "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "cat a.png"}}],
    })
    req["messages"].append({
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}},
            {"type": "tool_reference", "tool_name": "Bash"},
        ]}],
    })
    E.validate_request(req)
    assert E.has_converter_dropped_media(req) is True
    hidden, counts, originals = E.hide_media_data(req)
    assert counts == {"image": 1, "document": 0}
    ptr = "/messages/4/content/0/content/0"
    assert ptr in originals
    assert hidden["messages"][4]["content"][0]["content"][0]["source"]["type"] == "omitted"
    assert len(E.attachments(hidden, originals)) == 1

    # Eliding the message removes its attachment without deep-copying the request.
    elided_copy = copy.deepcopy(hidden)
    elided_copy["messages"][4] = {"role": "user", "content": T.ELISION % 100}
    assert E.attachments(elided_copy, originals) == []
    # attachments() must not deepcopy trimmed (read-only walk over original blocks).
    sentinel = object()
    hidden_probe = copy.deepcopy(hidden)
    hidden_probe["opaque"] = sentinel
    assert len(E.attachments(hidden_probe, originals)) == 1
    assert hidden_probe["opaque"] is sentinel
    # Untouched signatures / cache metadata remain exact across validate_request & hide_media_data.
    sig_req = _request()
    sig_req["system"][0]["cache_control"] = {"type": "ephemeral"}
    sig_req["messages"][1]["content"] = [
        {"type": "thinking", "thinking": "chain", "signature": "sig_opaque_123"},
        {"type": "text", "text": "Recorded."},
    ]
    E.validate_request(sig_req)
    sig_hidden, _, _ = E.hide_media_data(sig_req)
    assert sig_hidden["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert sig_hidden["messages"][1]["content"][0]["signature"] == "sig_opaque_123"
    # Malformed strict input is still rejected with bounded Invalid codes.
    bad_role = _request()
    bad_role["messages"][0]["role"] = "tool"
    with pytest.raises(E.Invalid, match="invalid_message"):
        E.validate_request(bad_role)
    bad_text = _request()
    bad_text["messages"][0]["content"] = [{"type": "text", "text": 123}]
    with pytest.raises(E.Invalid, match="invalid_text"):
        E.validate_request(bad_text)

    # Unsupported blocks named from closed KNOWN_BLOCKS; unknown strings map to "other".
    bad = _request()
    bad["messages"][0]["content"] = [
        {"type": "server_tool_use", "id": "s1"},
        {"type": "custom_secret_block_name"},
    ]
    with pytest.raises(E.Invalid, match="unsupported_content_type"):
        E.validate_request(bad)
    ub = E.unsupported_blocks(bad)
    assert ub == {"server_tool_use@user": 1, "other@user": 1}
    assert "custom_secret_block_name" not in json.dumps(ub)


def test_dynamic_tool_updates_and_response_validation() -> None:
    req = _request()
    req["messages"][0]["content"] = [
        {"type": "text", "text": "hello"},
        {"type": "tool_addition", "tool": {"definition": {"name": "Read"}}},
        {"type": "tool_removal", "tool": {"name": "Read"}},
    ]
    E.validate_request(req)
    with pytest.raises(E.Invalid, match="empty_or_thinking_only"):
        E.validate_response({"type": "message", "stop_reason": "end_turn",
                             "content": [{"type": "thinking", "thinking": "hmm"}]})
    with pytest.raises(E.Invalid, match="incomplete_response"):
        E.validate_response({"type": "message", "stop_reason": "max_tokens",
                             "content": [{"type": "text", "text": "cut"}]})


# -- offload_turn & elision -------------------------------------------------------------
def test_locate_turn_and_injected_wrapper_annotation() -> None:
    req = _request("<system-reminder>\nTask finished\n</system-reminder>")
    turn = T.locate_turn(req, injected_wrappers=[("<system-reminder>", "</system-reminder>")])
    assert turn["kind"] == "user_message"
    assert turn["input_refs"] == ["/messages/2/content"]
    assert turn["injected_context_refs"] == ["/messages/2/content"]

    # Mixed message: only the wrapped block is annotated.
    req["messages"][2]["content"] = [
        {"type": "text", "text": "<system-reminder>\nhook output\n</system-reminder>"},
        {"type": "text", "text": "Fix the test now."},
    ]
    turn2 = T.locate_turn(req, injected_wrappers=[("<system-reminder>", "</system-reminder>")])
    assert turn2["injected_context_refs"] == ["/messages/2/content/0/text"]
    assert "/messages/2/content/1/text" in turn2["input_refs"]

    # Pending tool call forces ambiguous.
    req_pending = _request()
    req_pending["messages"].append({"role": "assistant", "content": [
        {"type": "tool_use", "id": "t9", "name": "Bash", "input": {"command": "ls"}}]})
    turn_p = T.locate_turn(req_pending)
    assert turn_p["kind"] == "ambiguous"
    assert "pending_tool_results" in turn_p["ambiguities"]


def test_elision_preserves_lead_claude_md_instructions_and_tool_groups() -> None:
    prefix = "<system-reminder>\nContents of CLAUDE.md:"
    big = "x" * 2000
    req = _request()
    req["messages"] = [
        {"role": "user", "content": "Compaction summary: " + big},
        {"role": "assistant", "content": "Understood summary."},
        {"role": "user", "content": prefix + " always keep tests isolated. " + big},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_1", "name": "Bash",
                                           "input": {"command": "echo " + big}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": big}]},
        {"role": "assistant", "content": "Middle note: " + big},
        {"role": "user", "content": "Middle follow-up: " + big},
        {"role": "assistant", "content": "Latest reply."},
        {"role": "user", "content": "Report status."},
    ]
    original = copy.deepcopy(req)
    measure = lambda body: max(1, len(E.encoded(body)) // 4)
    trimmed, elided = T.elide_request(req, budget_tokens=2000, measure=measure, keep_prefixes=[prefix])
    assert req == original, "original request must never be mutated"
    assert len(trimmed["messages"]) == len(original["messages"]), "indices must not shift"
    # Lead (0..2 including CLAUDE.md at index 2) and current turn (7..8) survive untouched.
    for idx in (0, 1, 2, 7, 8):
        assert idx not in elided
        assert trimmed["messages"][idx] == original["messages"][idx]
    # Tool pair (3, 4) must be elided together so no orphan tool_result occurs.
    assert (3 in elided) == (4 in elided)
    E.validate_request(trimmed)

    # Negative control: without keep_prefixes, index 2 is elided first.
    _, elided_no_prefix = T.elide_request(req, budget_tokens=2000, measure=measure, keep_prefixes=())
    assert 2 in elided_no_prefix

    # Prefix inside a tool_result or assistant message must NOT protect that message.
    req_tr = copy.deepcopy(req)
    req_tr["messages"][2] = {"role": "user", "content": "ordinary text " + big}
    req_tr["messages"][4]["content"][0]["content"] = prefix + " read from disk " + big
    _, elided_tr = T.elide_request(req_tr, budget_tokens=2000, measure=measure, keep_prefixes=[prefix])
    assert 4 in elided_tr


# -- offload_policy ---------------------------------------------------------------------
def test_deterministic_guards_human_and_tool_error() -> None:
    wrappers = [("<system-reminder>", "</system-reminder>")]
    blocks = tuple(wrappers) + (("<task-notification>", "</task-notification>"),)
    # Plain typed human message -> guarded.
    req = _request("Why did this fail?")
    turn = T.locate_turn(req, injected_wrappers=wrappers)
    assert P.offload_guard(turn, req, client_blocks=blocks) == P.GUARD_HUMAN

    # Queued user message inside system-reminder wrapper -> STILL guarded.
    req_q = _request("<system-reminder>\nThe user sent a new message while you were working: stop!\n</system-reminder>")
    turn_q = T.locate_turn(req_q, injected_wrappers=wrappers)
    assert P.offload_guard(
        turn_q, req_q, human_markers=("The user sent a new message while you were working:",),
        client_blocks=blocks) == P.GUARD_HUMAN

    # Pure wrapped notification or bare task-notification -> NOT guarded.
    req_n = _request("<task-notification><status>running</status></task-notification>")
    turn_n = T.locate_turn(req_n, injected_wrappers=wrappers)
    assert P.offload_guard(turn_n, req_n, client_blocks=blocks) is None

    # Errored tool result or rejection text -> GUARD_TOOL.
    req_err = _request()
    req_err["messages"] = [
        {"role": "user", "content": "Run test."},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "exit 1", "is_error": True}]},
    ]
    turn_err = T.locate_turn(req_err)
    assert P.offload_guard(turn_err, req_err) == P.GUARD_TOOL

    req_rej = copy.deepcopy(req_err)
    req_rej["messages"][2]["content"][0] = {
        "type": "tool_result", "tool_use_id": "t1",
        "content": "The user doesn't want to proceed with this tool use", "is_error": False,
    }
    assert P.offload_guard(
        T.locate_turn(req_rej), req_rej,
        rejection_markers=("The user doesn't want to proceed with this tool use",)) == P.GUARD_TOOL


def test_parse_decision_recitation_fencing_and_fingerprints() -> None:
    req = _request()
    # Fenced JSON with lead-in sentence is unwrapped, all downstream checks still run.
    fenced = "Here is the verdict:\n```json\n" + json.dumps(_verdict()) + "\n```"
    out = P.parse_decision(_reply(fenced), req)
    assert out["valid"] is True and out["action"] == "offload" and out["recitation"] == "ok"

    # Two objects or unterminated JSON refused.
    assert P.parse_decision(_reply(json.dumps(_verdict()) + " {}"), req)["error"] == "verdict_has_extra_objects"
    assert P.parse_decision(_reply('{"decision": "offload"'), req)["error"] == "verdict_object_unterminated"

    # String "false" for boolean flag is refused.
    bad_bool = _verdict()
    bad_bool["needs"]["infer_new_facts"] = "false"
    res_bool = P.parse_decision(_reply(bad_bool), req)
    assert res_bool["valid"] is False and res_bool["action"] == "keep"

    # Citing an elided message is refused.
    res_elided = P.parse_decision(_reply(_verdict()), req, elided=[0])
    assert res_elided["valid"] is True and res_elided["action"] == "keep"
    assert res_elided["gate"] == "recitation_unverifiable:recited_source_was_elided"

    # Human turn citing itself as recited source is blocked.
    self_cite = _verdict(recited=[{"claim": "progress", "ref": "/messages/2/content",
                                   "quote": "Report the recorded progress."}])
    res_self = P.parse_decision(_reply(self_cite), req)
    assert res_self["action"] == "keep"
    assert res_self["gate"] == "recitation_unverifiable:recited_source_is_the_current_turn"

    # Fingerprint carries shapes only, never conversation prose.
    bad_anchor = _verdict()
    bad_anchor["current_task"]["anchor"]["quote"] = "SECRET_USER_PROSE_NEVER_LOGGED"
    bad_anchor["reason"] = "SECRET_REASON_NEVER_LOGGED"
    res_fp = P.parse_decision(_reply(bad_anchor), req)
    assert res_fp["valid"] is False
    fp_json = json.dumps(res_fp["fingerprint"])
    assert "SECRET_USER_PROSE_NEVER_LOGGED" not in fp_json
    assert "SECRET_REASON_NEVER_LOGGED" not in fp_json
    assert res_fp["fingerprint"]["quote_found"] == "nowhere"


def test_route_alias_and_no_model_identity_in_prompt() -> None:
    assert P.route_alias("offload") == "offload"
    with pytest.raises(E.Invalid):
        P.route_alias("openai/gpt-5")
    for forbidden in ("gpt-", "claude-", "gemini-", "codex", "antigravity", "system-reminder"):
        assert forbidden not in P.PROMPT.lower()
        assert forbidden not in P.CLOSING.lower()
    # Template line inside PROMPT parses as valid JSON with exact FIELDS.
    line = next(l for l in P.PROMPT.splitlines() if l.startswith('{"current_task"'))
    assert set(json.loads(line)) == P.FIELDS


def test_slim_probe_request_prefix_cache_order_and_probe_budget() -> None:
    repeated_sys = "Repeated task reminder block: " + ("tasks list line\n" * 40)
    big_schema = {"type": "object", "properties": {f"arg_{i}": {"type": "string", "description": "x" * 200} for i in range(25)}}
    req = _request("Report the recorded progress.")
    req["tools"] = [
        {"name": "Bash", "description": "Run a shell command.\nExtra details that can be omitted.", "input_schema": big_schema},
        {"name": "Read", "description": "Read a file.", "input_schema": big_schema},
    ]
    req["messages"] = [
        {"role": "user", "content": "Baseline recorded: 148 tests green, 56 mutants killed."},
        {"role": "system", "content": repeated_sys},
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "Very long internal reasoning " * 100, "signature": "sig_123"},
            {"type": "text", "text": "Recorded."},
        ]},
        {"role": "system", "content": repeated_sys},
        {"role": "user", "content": "Report the recorded progress."},
    ]
    original = copy.deepcopy(req)
    meta: dict = {}
    probe = P.classifier_body(req, route="offload-classifier", probe_budget_tokens=2000, out=meta)
    assert req == original, "classifier_body must never mutate original request"
    assert isinstance(probe["system"], list) and probe["system"][0].get("cache_control") == {"type": "ephemeral"}

    raw_blk0 = probe["messages"][0]["content"][0]["text"]
    # Static fields precede messages for implicit prefix cache stability.
    assert raw_blk0.index('"system":') < raw_blk0.index('"tools":') < raw_blk0.index('"messages":')
    parsed = json.loads(raw_blk0)["request"]
    # Tools preserve exact array length/indices while dropping bulky input_schema trees.
    assert [t["name"] for t in parsed["tools"]] == ["Bash", "Read"]
    assert parsed["tools"][0]["input_schema"] == {"type": "object"}
    assert "Extra details" not in parsed["tools"][0]["description"]
    # Historical thinking replaced in-place without shifting block index 1 (text).
    assert parsed["messages"][2]["content"][0] == {"type": "thinking", "omitted": True}
    assert parsed["messages"][2]["content"][1] == {"type": "text", "text": "Recorded."}
    # Earlier duplicate system message stays verbatim (prefix-cache stable); later duplicate references /messages/1/content.
    assert parsed["messages"][1]["content"] == repeated_sys
    assert parsed["messages"][3]["content"].startswith("[duplicate of /messages/1/content")

    # Consecutive turns share identical leading bytes through system + tools + earlier messages.
    req_next = copy.deepcopy(req)
    req_next["messages"].append({"role": "assistant", "content": "All green."})
    req_next["messages"].append({"role": "user", "content": "Any failures?"})
    probe_next = P.classifier_body(req_next, route="offload-classifier")
    raw_next = probe_next["messages"][0]["content"][0]["text"]
    shared_head = raw_blk0[:raw_blk0.index('"Report the recorded progress."')]
    assert raw_next.startswith(shared_head)

