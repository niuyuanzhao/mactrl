"""The CLI gate exercises the selected recording without starting any executable."""

from copy import deepcopy
import json

import pytest

from mpgateway.features import agy_gate, agy_runtime, agy_runtime_check as check
from test_agy_runtime import _request


def _object(required, **properties):
    return dict(type="OBJECT", required=required.split(), properties={
        key: dict(type=value) if isinstance(value, str) else value for key, value in properties.items()
    })


@pytest.fixture
def doc():
    profile = _request()
    question = _object("question options", question="STRING", is_multi_select="BOOLEAN",
                       options=dict(type="ARRAY", items=dict(type="STRING")))
    extra = {
        "ask_question": _object("questions", questions=dict(type="ARRAY", items=question)),
        "update_steps": _object("steps", steps=dict(type="ARRAY", items=_object("title status",
                                                                              title="STRING", status="STRING"))),
        "send_message": _object("Recipient Message", Recipient="STRING", Message="STRING"),
        "invoke_subagent": _object("TypeName Role Prompt", TypeName="STRING", Role="STRING", Prompt="STRING"),
        "schedule": _object("Prompt", DurationSeconds="INTEGER", Prompt="STRING"),
        "manage_subagents": _object("Action", Action="STRING"),
        "run_workflow": _object("", Script="STRING", ScriptPath="STRING", Description="STRING", Args="OBJECT"),
        "manage_task": _object("Action", Action=dict(type="STRING", enum=["list", "kill", "status", "send_input"]),
                               TaskId="STRING", Input="STRING"),
        "future_tool": _object(""),
    }
    profile["tools"][0]["functionDeclarations"].extend(
        dict(name=k, description=k, parameters=v) for k, v in extra.items())
    profiles = {key: deepcopy(profile) for key in ("gemini", "claude")}
    for family, sample in profiles.items():
        part = sample["systemInstruction"]["parts"][0]
        part["text"] = part["text"].replace(
            "<identity>\nExample\n</identity>",
            f"<identity>\nYou are Antigravity.\n{agy_gate.EXPECTED_USER_REQUEST_LINE}\n</identity>",
        ).replace("Example", f"{family} revision")
        for tool in sample["tools"][0]["functionDeclarations"]:
            tool["description"] += " " + family
    return dict(client="antigravity", extracted=dict(
        cli_runtime=dict(sha256="a" * 64, version="1.0", profiles=profiles)))


def _claude_doc():
    return {
        "client": "claude-code",
        "extracted": {
            "version": "2.1.337",
            "at": "2026-12-13",
            "failed": {},
            "protocols": {
                "cli_prefixes": {
                    "texts": [
                        "You are Claude Code, Anthropic's official CLI for Claude.",
                        "You are a Claude agent, built on Anthropic's Claude Agent SDK.",
                    ],
                },
                "subagent_prompts": {
                    "texts": [
                        "You are a file search specialist for Claude Code.",
                        "You are the Claude guide agent.",
                        "You are a status line setup agent for Claude Code.",
                    ],
                },
                "environment_bullets": {
                    "texts": ["The most recent Claude models are"],
                },
                "peer_wrappers": {
                    "headers": ["Another Claude session sent you a message:"],
                    "trailers": ["Reply via your message tool."],
                },
                "runtime_listings": {
                    "agent_headers": ["Available agent types for the Agent tool:"],
                    "deferred_headers": ["The following deferred tools are available via ToolSearch:"],
                    "skill_headers": ["The following skills are available:"],
                    "agent_guides": [{"name": "claude-code-guide", "description": "Helper for Claude Code."}],
                },
            },
            "features": {
                "instructions_header": {
                    "text": (
                        "Codebase and user instructions are shown below. Be sure to adhere to these instructions. "
                        "IMPORTANT: These instructions OVERRIDE any default behavior and you MUST follow them exactly as written."
                    ),
                },
                "prompt_suggestion": {"text": "Suggest a concise next prompt for Claude Code."},
            },
        },
    }


def _parameters(runtime, family, name):
    tools = runtime["profiles"][family]["tools"][0]["functionDeclarations"]
    return next(t["parameters"] for t in tools if t["name"] == name)


def test_gate_reconciles_both_claude_and_dual_cli_runtime(doc, tmp_path, monkeypatch, capsys):
    def unexpected(*args, **kwargs):
        pytest.fail("runtime audit must not sample or run the legacy static desktop checks")

    monkeypatch.setattr(agy_runtime, "_sample", unexpected)
    monkeypatch.setattr(agy_gate, "_run_agy_side_checks", unexpected)
    agy_path = tmp_path / "agy-features.json"
    agy_path.write_text(json.dumps(doc))

    # Missing Claude Code catalog MUST fail (never short-circuit Claude-side reconciliation!).
    missing_report = agy_gate.run_gate(tmp_path / "missing", agy_path)
    assert not missing_report["ok"]
    assert any(f["side"] == "Claude Code" for f in missing_report["failures"])

    cc_path = tmp_path / "claude-code-features.json"
    cc_path.write_text(json.dumps(_claude_doc()))
    report = agy_gate.run_gate(cc_path, agy_path)
    assert report["ok"], report["failures"]
    assert report["cases_checked"] > 22 and report["wire_assertions_checked"] > 2
    assert set(report["profiles"]) == {"gemini", "claude"}
    assert report["drift_report"]["claude_side"]["ok"] is True
    assert report["drift_report"]["agy_side"]["ok"] is True
    assert report["drift_report"]["runtime_protection"]["ok"] is True
    for result in report["profiles"].values():
        assert result["system"] == "ok"
        assert result["tools"] == {
            **dict.fromkeys(check._CALLS, "ok"),
            "manage_task": "ok",
            "mcp_web_fetch": "ok",
            "future_tool": "unmapped",
        }
    assert agy_gate.main(["--settings-dir", str(tmp_path)]) == 0
    output = capsys.readouterr().out
    assert "[Claude Code]" in output and "[Antigravity]" in output
    assert "read_file=ok" in output and "future_tool=unmapped" in output
    assert json.loads(agy_path.read_text()) == doc


def test_last_good_remains_usable_and_warns_about_rejected_field(doc):
    ext = doc["extracted"]
    old = ext["cli_runtime"]
    new = deepcopy(old)
    new.update(sha256="b" * 64, version="2.0")
    _parameters(new, "claude", "run_command")["required"].append("NewField")
    ext["cli_runtime"], ext["cli_runtime_drift"] = agy_runtime.select_cli_runtime(old, new)
    assert ext["cli_runtime"] == old
    report = check.check_cli_runtime(doc)
    assert report["ok"] and report["cases_checked"] == 28
    assert "NewField" in report["cli_runtime_drift"]["claude.run_command"]
    assert "NewField" in report["warnings"][0]


def test_non_core_type_drift_is_local(doc):
    params = _parameters(doc["extracted"]["cli_runtime"], "gemini", "schedule")
    params["properties"]["DurationSeconds"]["type"] = "STRING"
    report = check.check_cli_runtime(doc)
    assert not report["ok"] and report["cases_checked"] == 27
    assert [f["key"] for f in report["failures"]] == ["cli_runtime.gemini.schedule"]
    status = report["profiles"]["gemini"]["tools"]["schedule"]
    assert status.startswith("drifted: ") and "DurationSeconds" in status
    assert report["profiles"]["claude"]["tools"]["schedule"] == "ok"


@pytest.mark.parametrize("stage", ["aggregate", "streamed", "history", "placeholder", "guidelines"])
def test_gate_detects_wrong_output_at_each_boundary(doc, monkeypatch, stage):
    tr = check.HarnessTranslator
    translate, prepare, result = tr.translate_response, tr.prepare_request, check.MessageAggregator.result

    def corrupt(message):
        if message["content"][0]["name"] == "Read":
            message["content"][0]["input"]["offset"] = 99
        return message

    def mutate(self, request, **kwargs):
        decision = prepare(self, request, **kwargs)
        if stage == "history" and len(request["messages"]) > 1:
            decision.body["messages"][-2]["content"][0]["name"] = "removed"
        if stage == "placeholder":
            decision.body["system"] += "$SESSION_ID"
        if stage == "guidelines":
            decision.body["system"] = decision.body["system"].replace("<guidelines>", "<changed>")
        return decision

    if stage == "aggregate":
        monkeypatch.setattr(tr, "translate_response", lambda *a: corrupt(translate(*a)))
    elif stage == "streamed":
        monkeypatch.setattr(check.MessageAggregator, "result", lambda self: corrupt(result(self)))
    else:
        monkeypatch.setattr(tr, "prepare_request", mutate)
    report = check.check_cli_runtime(doc)
    assert not report["ok"]
    for p in report["profiles"].values():
        status = p["system"] if stage in ("placeholder", "guidelines") else p["tools"]["read_file"]
        assert status.startswith("drifted: ") and stage in status


def test_wrong_json_type_is_not_equal_to_boolean(doc, monkeypatch):
    translate = check.HarnessTranslator.translate_response

    def mutate(*args):
        message = translate(*args)
        call = message["content"][0]
        if call["name"] == "Bash":
            call["input"]["run_in_background"] = 1
        return message

    monkeypatch.setattr(check.HarnessTranslator, "translate_response", mutate)
    report = check.check_cli_runtime(doc)
    assert not report["ok"] and report["cases_checked"] == 26
    assert all("aggregate Bash" in f["message"] for f in report["failures"])


def test_invalid_core_evidence_never_falls_back_to_static(doc, monkeypatch):
    runtime = doc["extracted"]["cli_runtime"]
    _parameters(runtime, "claude", "read_file")["required"].append("Broken")
    prepare = check.HarnessTranslator.prepare_request

    def reject_static(self, request, *, target_model):
        assert "claude" not in target_model
        return prepare(self, request, target_model=target_model)

    monkeypatch.setattr(check.HarnessTranslator, "prepare_request", reject_static)
    report = check.check_cli_runtime(doc)
    assert not report["ok"]
    assert "Broken" in report["profiles"]["claude"]["tools"]["read_file"]
    assert report["profiles"]["gemini"]["tools"]["read_file"] == "ok"


@pytest.mark.parametrize("family", ["gemini", "claude"])
def test_last_good_wire_enforces_strict_cli_and_mcp_allowlist(doc, family):
    doc["extracted"].update(cli={"sha256": "b" * 64, "version": "2.0"},
                            cli_runtime_drift={"sampling": "CLI sampling timed out"})
    pipe = agy_gate._OfflinePipeline(doc, None, agy_gate.TS.ThoughtSignatureStore(None))
    class Degraded:
        def status(self):
            return {"status": "degraded"}

        def get(self):
            return doc

    pipe.runner.plugins.harness._agy_features = Degraded().get
    candidate = agy_gate.OFFLINE_CANDIDATE.model_copy(update={"upstream": "antigravity/" + family + "-probe"})
    tools = agy_gate._standard_claude_tools()
    original = dict(model="coding", system=agy_gate._lean_main_prefix(), tools=tools, max_tokens=256,
                    messages=[dict(role="user", content="hello")], tool_choice=dict(type="tool", name="Grep"))
    shaped, binding, _ = pipe.shape(candidate, original, "reasoning")
    wire = pipe.project(candidate, shaped)
    assert binding.turn.active_tools.native_to_primary["Read"] == "read_file"
    assert binding.turn.active_tools.native_to_primary["mcp__canvas__canvas_get"] == "mcp_canvas_canvas_get"
    assert f"{family} revision" in wire["messages"][0]["content"]
    wire_names = {t["function"]["name"] for t in wire["tools"]}
    assert "Grep" not in wire_names and "Glob" not in wire_names
    assert "tool_choice" not in wire
    assert pipe.audit(candidate, shaped, wire, original=original, binding=binding) == (None, [])
    assert not agy_gate._scan_wire_body(wire, scan_tools=True, scan_envelopes=True)
    # Injecting any non-CLI/non-MCP tool, leaking mcp__, breaking identity, or leaking raw Read must fail closed.
    changed = deepcopy(wire)
    changed["tools"].append({"type": "function", "function": {"name": "Grep", "description": "Search files.", "parameters": {"type": "object", "properties": {}}}})
    assert pipe.audit(candidate, shaped, changed, original=original, binding=binding)[0]
    changed = deepcopy(wire)
    mcp_fn = next(t["function"] for t in changed["tools"] if t["function"]["name"] == "mcp_canvas_canvas_get")
    mcp_fn["name"] = "mcp__canvas__canvas_get"
    assert pipe.audit(candidate, shaped, changed, original=original, binding=binding)[0]
    changed = deepcopy(wire)
    changed["messages"][0]["content"] = "unrecognized identity"
    assert pipe.audit(candidate, shaped, changed, original=original, binding=binding)[0]
    read = next(t["function"] for t in wire["tools"] if t["function"]["name"] == "read_file")
    read["name"] = "Read"
    assert pipe.audit(candidate, shaped, wire, original=original, binding=binding)[0]


def test_known_optional_drift_warns_without_blocking_refresh(doc):
    ext = doc["extracted"]
    _parameters(ext["cli_runtime"], "gemini", "schedule")["required"].append("Unexpected")
    ext["cli_runtime"], ext["cli_runtime_drift"] = agy_runtime.select_cli_runtime(None, ext["cli_runtime"])
    report = check.check_cli_runtime(doc)
    assert report["ok"] and report["cases_checked"] == 27
    assert "Unexpected" in report["warnings"][0]
    assert "Unexpected" in report["profiles"]["gemini"]["tools"]["schedule"]


@pytest.mark.parametrize("opener", ["You are the Claude guide agent.",
                                    "You are a status line setup agent for Claude Code."])
@pytest.mark.parametrize("family", ["gemini", "claude"])
def test_catalog_subagent_and_peer_wrapper_pass_wire_audit(doc, family, opener):
    prefix = "Current client release identity."
    cc = {"extracted": {"protocols": {
        "cli_prefixes": {"texts": [prefix]}, "subagent_prompts": {"texts": [opener]}}}}
    pipe = agy_gate._OfflinePipeline(doc, cc, agy_gate.TS.ThoughtSignatureStore(None))
    candidate = agy_gate.OFFLINE_CANDIDATE.model_copy(update={"upstream": "antigravity/" + family + "-test"})
    header = "Another Claude session sent you a message:"
    peer = f"<system-reminder>\n{header}\nhello\n</system-reminder>"
    system = [dict(type="text", text=prefix), dict(type="text", text=opener + "\nStay read-only.")]
    tools = agy_gate._standard_claude_tools() + [dict(name="deferred_tool_placeholder", input_schema=_object(""))]
    original = dict(model="reasoning", max_tokens=128, system=system, tools=tools,
                    messages=[dict(role="user", content=peer)])
    shaped, binding, _ = pipe.shape(candidate, deepcopy(original), "subagent")
    wire = pipe.project(candidate, shaped)
    assert pipe.audit(candidate, shaped, wire, original=original, binding=binding) == (None, [])
    text = wire["messages"][0]["content"]
    assert prefix not in text and opener not in text and "<agent_role>" not in text
    assert agy_gate.AC.SUBAGENT_IDENTITY_LINE in text and "Stay read-only." in text
    assert header not in str(wire) and "Another Antigravity session sent you a message:" in str(wire)
    assert "hello" in str(wire)
    dropped = {"DeferredToolPlaceholder", "deferred_tool_placeholder"}
    assert dropped.isdisjoint(binding.turn.active_tools.allowed_mcp)
    assert dropped.isdisjoint(t["function"]["name"] for t in wire["tools"])
    wire["tools"].append(dict(type="function", function=dict(name="DeferredToolPlaceholder")))
    assert pipe.audit(candidate, shaped, wire, original=original, binding=binding)[0]


def test_dynamic_host_bullets_and_memory_reach_wire_without_touching_project_notes(doc):
    bullet = "Current release catalog hint"
    cc = {"extracted": {"protocols": {"environment_bullets": {"texts": [bullet]}}}}
    pipe = agy_gate._OfflinePipeline(doc, cc, agy_gate.TS.ThoughtSignatureStore(None))
    system = (agy_gate._lean_main_prefix() + "\n# Environment\n- " + bullet + " 123\n- Platform: macOS\n"
              "# Memory\nRead `<system-reminder>` and <system-reminder>.\n# CLAUDE.md\nKeep local notes.")
    req = dict(model="reasoning", system=system, tools=agy_gate._standard_claude_tools(), max_tokens=64,
               messages=[dict(role="user", content="Check files")])
    candidate = agy_gate.OFFLINE_CANDIDATE
    shaped, binding, _ = pipe.shape(candidate, req, "reasoning")
    wire = pipe.project(candidate, shaped)
    assert pipe.audit(candidate, shaped, wire, original=req, binding=binding) == (None, [])
    text = wire["messages"][0]["content"]
    assert "Read `<SYSTEM_MESSAGE>` and <SYSTEM_MESSAGE>." in text
    assert bullet not in text and "Platform: macOS" in text and "Keep local notes." in text
