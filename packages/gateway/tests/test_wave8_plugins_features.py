"""Feature-record syncs (model-context, codex), macctl command/phase contract, and channel prompt shaping."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from fastapi.responses import JSONResponse

from mpgateway import commands
from mpgateway import features
from mpgateway.config import CandidateSpec, GatewayConfigLoader
from mpgateway.features import codex, model_context
from mpgateway.offload_wiring import OffloadWiring
from mpgateway.plugins import load_plugin_bundle
from mpgateway_offload import claude_code_requests as CC

REGISTRY = {"copilot": [{"id": "cp-1", "context_length": 64000}],
            "claude": [{"id": "model-a", "context_length": 200000, "max_completion_tokens": 64000},
                       {"id": "model-b"}],
            "gemini": [{"id": "model-c", "context_length": 1048576}]}


def _cpa_binary(root: Path, registry: dict = REGISTRY, version: str = "9.9.9") -> Path:
    path = root / "Cellar" / "cliproxyapi" / version / "bin" / "cliproxyapi"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x7fELF junk {not json\x00" + json.dumps(registry, indent=2).encode() + b"\x00trailer")
    return path


def _record(path: Path) -> Path:
    path.write_text(json.dumps({"extracted": {}, "vendor": {"x/y": {"source": "https://docs.example/y"}},
                                "measured": {}}, indent=2) + "\n")
    return path


def test_model_context_sync_extracts_in_place_and_is_quiet_when_unchanged(tmp_path: Path) -> None:
    record = _record(tmp_path / "model-context.json")
    inode = record.stat().st_ino
    binary = _cpa_binary(tmp_path)
    outcome = model_context.sync(record, binary=binary, today="2026-12-05")
    assert outcome.status == "changed" and outcome.ok and "3 channels / 4 models (1 without context_length)" in \
        outcome.message
    doc = json.loads(record.read_text())
    assert record.stat().st_ino == inode, "bind-mounted record must keep its inode"
    assert doc["vendor"] == {"x/y": {"source": "https://docs.example/y"}}
    block = doc["extracted"]
    assert block["cpa_version"] == "9.9.9" and block["declared"]["claude"]["model-a"]["context_length"] == 200000
    assert block["declared"]["claude"]["model-b"] == {"context_length": None, "max_completion_tokens": None}
    before = record.read_bytes()
    assert model_context.sync(record, binary=binary, today="2026-12-06").status == "ok"
    assert record.read_bytes() == before


def test_model_context_keeps_last_good_on_bad_extraction_and_skips_without_binary(tmp_path: Path) -> None:
    record = _record(tmp_path / "model-context.json")
    model_context.sync(record, binary=_cpa_binary(tmp_path), today="2026-12-05")
    good = json.loads(record.read_text())["extracted"]["declared"]
    broken = tmp_path / "broken" / "cliproxyapi"
    broken.parent.mkdir()
    broken.write_bytes(b"no registry here")
    outcome = model_context.sync(record, binary=broken, today="2026-12-07")
    assert outcome.status == "failed" and not outcome.ok and outcome.exit_code == 1
    block = json.loads(record.read_text())["extracted"]
    assert block["declared"] == good and block["failed"] == {"registry": "registry_anchor_not_unique_0"}
    assert block["kept_from_previous"] == ["claude", "copilot", "gemini"]
    before = record.read_bytes()
    assert model_context.sync(record, binary=tmp_path / "missing").status == "skipped"
    assert record.read_bytes() == before
    check = model_context.sync(record, binary=_cpa_binary(tmp_path / "v2", version="10.0.0"), check=True)
    assert check.status == "changed" and not check.changed and record.read_bytes() == before


def test_record_write_restores_previous_bytes_when_validation_fails(tmp_path: Path) -> None:
    from mpgateway.features.record import load_revision, publish_record, write_record_inplace

    path = tmp_path / "r.json"
    path.write_text('{"ok": true}\n')
    inode = path.stat().st_ino

    def reject(doc):
        raise ValueError("invalid")

    with pytest.raises(ValueError):
        write_record_inplace(path, {"ok": False}, reject)
    assert path.read_text() == '{"ok": true}\n'
    assert path.stat().st_ino == inode

    # CAS must reject concurrent modification against the digest observed during derivation.
    prior, err = load_revision(path, lambda d: d, label="test record")
    assert err is None and prior is not None
    path.write_text('{"ok": "concurrent"}\n')
    conflict = publish_record(prior, {"ok": "stale"}, lambda d: d)
    assert conflict is not None and not conflict.ok and "DigestMismatchError" in conflict.message
    assert path.read_text() == '{"ok": "concurrent"}\n'

    # Create race when prior was absent must fail explicitly without clobbering the winner.
    new_path = tmp_path / "created.json"
    absent_prior, err2 = load_revision(new_path, lambda d: d, label="new record", default=lambda: {})
    assert err2 is None and absent_prior is not None and absent_prior.digest is None
    new_path.write_text('{"winner": true}\n')
    race = publish_record(absent_prior, {"loser": True}, lambda d: d)
    assert race is not None and not race.ok and "FileExistsError" in race.message
    assert new_path.read_text() == '{"winner": true}\n'


GUARDIAN = (b'"policy_template": "You are judging one planned coding-agent action.\\nRisk first.\\n\\n'
            b'# Evidence Handling\\n' + b"x" * 300 + b' {{ tenant_policy_config }}"'
            b"\x00You are acting as a first-step asynchronous security reviewer. Flag danger.\n\n# Rules\n"
            b"Output that token immediately and nothing else.gpt-9.9-sentinelguardianv2\x00"
            b'You may use read-only tool checks to gather any additional context you need before deciding. '
            b'{"outcome":"allow","risk_level":"low","user_authorization":"yes",\n"rationale": string\n}')


def test_codex_sync_extracts_three_contracts_and_keeps_failed_ones(tmp_path: Path) -> None:
    binary = tmp_path / "Caskroom" / "codex" / "1.2.3" / "codex"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(GUARDIAN)
    record = tmp_path / "codex-features.json"
    outcome = codex.sync(record, binary=binary, today="2026-12-05")
    assert outcome.status == "changed" and outcome.ok and "verified=3/3" in outcome.message
    doc = json.loads(record.read_text())
    features_doc = doc["extracted"]["features"]
    assert doc["client"] == "codex" and doc["extracted"]["binary"]["version"] == "1.2.3"
    assert features_doc["auto_review_policy"]["opener"] == "You are judging one planned coding-agent action.\nRisk first."
    assert features_doc["auto_review_policy"]["has_tenant_policy_slot"] is True
    assert features_doc["guardian_v2_async"]["default_model"] == "gpt-9.9-sentinel"
    inode = record.stat().st_ino
    binary.write_bytes(GUARDIAN.replace(b"asynchronous security reviewer", b"renamed reviewer"))
    broken = codex.sync(record, binary=binary, today="2026-12-06")
    assert broken.status == "failed" and broken.exit_code == 1 and record.stat().st_ino == inode
    kept = json.loads(record.read_text())["extracted"]
    assert kept["features"]["guardian_v2_async"]["verified"] is False
    assert kept["kept_from_previous"] == ["guardian_v2_async"] and "guardian_v2_async" in kept["failed"]
    assert codex.sync(record, binary=tmp_path / "nope").status == "skipped"


def test_codex_sync_reconstructs_split_rodata_json_contract(tmp_path: Path) -> None:
    split = (
        b'"policy_template": "You are judging one planned coding-agent action.\\nRisk first.\\n\\n'
        b'# Evidence Handling\\n' + b"x" * 300 + b' {{ tenant_policy_config }}"\x00'
        b"You are acting as a first-step asynchronous security reviewer. Flag danger.\n\n# Rules\n"
        b"Output that token immediately and nothing else.gpt-9.9-sentinelguardianv2\x00"
        b'For low-risk actions, give the final answer directly: {"outcome":"allow"}.\n\n'
        b'For anything else, use this JSON schema:\n{\n  "risk_level": "low",\n'
        b'  "user_authorization": "unknown",\n  "outcome": "allow",\n  "rationale": string\n}\x00'
        + b"Z" * 1024
        + b"You may use read-only tool checks to gather any additional context you need before deciding. "
        b"When you are ready to answer, your final message must be strict JSON.\n\n"
    )
    binary = tmp_path / "Caskroom" / "codex" / "0.177.4" / "codex"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(split)
    record = tmp_path / "codex-features.json"
    outcome = codex.sync(record, binary=binary, today="2026-12-13")
    assert outcome.status == "changed" and outcome.ok and "verified=3/3" in outcome.message
    doc = json.loads(record.read_text())
    contract = doc["extracted"]["features"]["guardian_json_contract"]
    assert contract["verified"] is True
    assert contract["text"].startswith("You may use read-only tool checks")
    assert contract["text"].endswith('"rationale": string\n}')
    assert "strict JSON.\n\nFor low-risk actions" in contract["text"]


def test_codex_sync_reconstructs_0180_far_split_rodata_json_contract(tmp_path: Path) -> None:
    split = (
        b'"policy_template": "You are judging one planned coding-agent action.\\nRisk first.\\n\\n'
        b'# Evidence Handling\\n' + b"x" * 300 + b' {{ tenant_policy_config }}"\x00'
        b"You are acting as a first-step asynchronous security reviewer. Flag danger.\n\n# Rules\n"
        b"Output that token immediately and nothing else.gpt-9.9-sentinelguardianv2\x00"
        b'For low-risk actions, give the final answer directly: {"outcome":"allow"}.\n\n'
        b"For anything else, use this JSON schema:\n\x00"
        b" When you are ready to answer, your final message must be strict JSON.\n\n\x00"
        + b"Z" * 32_768
        + b'{\n  "risk_level": "low" | "medium" | "high" | "critical",\n'
        b'  "user_authorization": "unknown" | "low" | "medium" | "high",\n'
        b'  "outcome": "allow" | "deny",\n  "rationale": string\n}'
        + b"Y" * 200
        + b"You may use read-only tool checks to gather any additional context you need before deciding."
    )
    binary = tmp_path / "Caskroom" / "codex" / "0.180.0" / "codex"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(split)
    record = tmp_path / "codex-features.json"
    outcome = codex.sync(record, binary=binary, today="2026-12-23")
    assert outcome.status == "changed" and outcome.ok and "verified=3/3" in outcome.message
    doc = json.loads(record.read_text())
    contract = doc["extracted"]["features"]["guardian_json_contract"]
    assert contract["verified"] is True
    assert contract["text"].startswith("You may use read-only tool checks")
    assert contract["text"].endswith('"rationale": string\n}')
    assert "strict JSON.\n\nFor low-risk actions" in contract["text"]


def test_macctl_command_and_phases(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    settings = tmp_path / "state" / "gateway" / "settings"
    settings.mkdir(parents=True)
    _record(settings / "model-context.json")
    profile = {"state_dir": str(tmp_path / "state"),
               "containers": {"gateway": {"cliproxyapi_binary": str(_cpa_binary(tmp_path))}}}
    assert features.resolve_settings_dir(profile) == settings
    dry = features.run_model_context_phase(profile, dry_run=True)
    assert dry["status"] == "changed" and dry["ok"] and not dry["changed"]
    assert json.loads((settings / "model-context.json").read_text())["extracted"] == {}
    assert features.run_model_context_phase(profile, dry_run=False)["changed"] is True
    assert features.run_claude_features_phase(profile, dry_run=True)["status"] == "skipped"
    assert features.run_agy_features_phase({"state_dir": str(tmp_path / "none")}, dry_run=True)["status"] == "skipped"
    assert features.run_agy_features_phase(
        {"state_dir": str(tmp_path / "state"),
         "containers": {"gateway": {"antigravity_binary": str(tmp_path / "missing-agy")}}},
        dry_run=True,
    )["status"] == "skipped"
    assert features.run_codex_features_phase(profile, dry_run=True)["status"] in ("skipped", "changed")
    assert commands.macctl_command(profile, "model-context", ["--check"]) == 0
    assert commands.macctl_command(profile, "bogus", []) == 2
    assert "unknown gateway command" in capsys.readouterr().err
    assert commands.macctl_command(None, "model-context", []) == 2
    assert commands.macctl_command(profile, "claude-features", ["--file", str(tmp_path / "missing.json")]) == 1
    assert commands.macctl_command(profile, "agy-features", ["--binary", str(tmp_path / "missing-agy")]) == 0
    assert commands.macctl_command(profile, "model-context", ["--bad-flag"]) == 2
    assert commands.main(["model-context", "--file", str(settings / "model-context.json"),
                          "--binary", str(tmp_path / "missing")]) == 0


@pytest.mark.parametrize("name", ["claude-features", "agy-features"])
def test_standard_feature_commands_run_gate_only_with_both_records(name, tmp_path, monkeypatch):
    from mpgateway.features import agy_gate
    from mpgateway.features.record import SyncOutcome

    calls = []
    profile = {"containers": {"gateway": {"settings_dir": str(tmp_path)}}}
    monkeypatch.setitem(commands._SYNCS, name, lambda *_args, **_kwargs: SyncOutcome("ok", True))
    monkeypatch.setattr(agy_gate, "main", lambda args, *, settings_dir: calls.append((args, settings_dir)) or 1)
    for path in (tmp_path / record for record in ("claude-code-features.json", "agy-features.json")):
        path.write_text("{}", encoding="utf-8")
    assert commands.macctl_command(profile, name, []) == 1
    assert commands.macctl_command(profile, name, ["--check"]) == 1
    assert calls == [(["--quiet-ok"], tmp_path)] * 2
    for flags in (["--skip-gate"], ["--binary", "fixture"], ["--file", str(path)]):
        assert commands.macctl_command(profile, name, flags) == 0
    assert len(calls) == 2
    assert commands.macctl_command(profile, "agy-gate", ["--json"]) == 1
    assert calls[-1] == (["--json"], tmp_path)
    path.unlink()
    assert commands.macctl_command(profile, name, ["--check"]) == 0
    assert features.run_agy_gate_phase(profile, dry_run=True)["status"] == "skipped"
    assert len(calls) == 3


def _candidate(channel: str, provider: str = "anthropic") -> CandidateSpec:
    return CandidateSpec(id=f"{channel}-x", provider=provider, model="m", base_url="http://u.invalid", channel=channel,
                         upstream=f"{channel}/m")


def test_channel_shaping_billing_identity_images(tmp_path: Path) -> None:
    claude_doc = tmp_path / "claude-code-features.json"
    claude_doc.write_text(json.dumps({"client": "claude-code", "extracted": {"protocols": {"cli_prefixes": {
        "match": "exact", "text": "You are Claude Code, Anthropic's official CLI for Claude.",
        "texts": ["You are Claude Code, Anthropic's official CLI for Claude.", "You are Extracted Opener."]}}}}))
    agy_doc = tmp_path / "agy-features.json"
    agy_doc.write_text(json.dumps({"extracted": {"identity": {"coding_opener": "You are Synthetic Antigravity."}}}))
    bundle = load_plugin_bundle(claude_features_path=claude_doc, agy_features_path=agy_doc)
    body = {"system": [{"type": "text", "text": "x-anthropic-billing-header: cc_version=1; cch=abc;"},
                       {"type": "text", "text": "You are Extracted Opener."}],
            "messages": [{"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": [
                    {"type": "text", "text": "caption"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}}]},
                {"type": "text", "text": "user words"}]}]}
    native, _ = bundle.prepare_candidate_payload(_candidate("claude"), body)
    assert native["system"] == body["system"], "OAuth Claude receives the body unchanged"
    console, _ = bundle.prepare_candidate_payload(_candidate("claude-api"), body)
    assert console["system"] == [{"type": "text", "text": "You are Claude, an interactive AI coding assistant."}]
    agy, _ = bundle.prepare_candidate_payload(_candidate("antigravity", "gemini"), body)
    assert agy["system"][0]["text"] == "You are Synthetic Antigravity."
    content = agy["messages"][0]["content"]
    assert content[0]["content"][1] == {"type": "text", "text": "[image t1#1] (shown after the tool results)"}
    assert content[1] == {"type": "text", "text": "[image t1#1]"} and content[2]["type"] == "image"
    assert content[3] == {"type": "text", "text": "[end of images returned by tools]"}
    assert content[4] == {"type": "text", "text": "user words"}
    assert body["messages"][0]["content"][0]["content"][1]["type"] == "image", "input is never mutated"
    stats = bundle.routes_views()["harness_translator"]["stats"]
    assert stats["billing_header_stripped"] == 2 and stats["claude_api_identity"] == 1
    assert stats["antigravity_identity"] == 1 and stats["tool_result_images_carried"] == 1


def test_codex_candidate_gets_guardian_framing_only_for_classifier_calls(tmp_path: Path) -> None:
    codex_doc = tmp_path / "codex-features.json"
    codex_doc.write_text(json.dumps({"client": "codex", "extracted": {"features": {
        "auto_review_policy": {"verified": True, "opener": "Synthetic guardian opener."}}}}))
    bundle = load_plugin_bundle(codex_features_path=codex_doc)
    body = {"system": "You are a security monitor for autonomous AI coding agents. Rules.",
            "messages": [{"role": "user", "content": "x"}], "metadata": {"mp_automode_protocol": "block"}}
    framed, _ = bundle.prepare_candidate_payload(_candidate("codex", "openai"), body)
    assert framed["system"] == "Synthetic guardian opener.\n\nRules." and "metadata" not in framed
    plain, _ = bundle.prepare_candidate_payload(_candidate("codex", "openai"), {k: v for k, v in body.items()
                                                                              if k != "metadata"})
    assert plain["system"] == body["system"]
    assert bundle.routes_views()["automode"]["providers"]["codex_guardian"]["counts"] == {
        "adapted": 1, "protocol:block": 1}


def test_auxiliary_route_example_drives_offload_wiring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    examples = Path(__file__).resolve().parents[3] / "examples"
    table = GatewayConfigLoader(examples / "routes.yaml", upstream_base_url="http://upstream.invalid/v1").table()
    auxiliary = table.members["auxiliary-fast"]
    assert len(auxiliary) == 9
    assert auxiliary[0]["upstream"] == "aistudio/gemini-3.5-flash-lite"
    assert auxiliary[1]["efforts"]["low"] == "minimal"
    assert (examples / "gateway.env.example").read_text().splitlines()[-1] == "OFFLOAD_FAST_PATH_ROUTE=auxiliary-fast"

    doc = json.loads((examples / "claude-code-features.json").read_text())
    opening = "most recent action in 3-5 words."
    closing = 'Good: "Reading worker.ts"'
    prompt = f"Describe your {opening} Do not use tools.\n\n{closing}"
    doc["extracted"] = {"path": "/fixture/client", "features": {
        "agent_summary": {"match": "contains_all", "text": opening, "requires": [opening, closing]}}}
    path = tmp_path / "claude-code-features.json"
    path.write_text(json.dumps(doc))
    bundle = load_plugin_bundle(claude_features_path=path)
    routes = {name: auxiliary for name in ("general-fast", "auxiliary-fast", "offload", "classifier", "subagent")}
    decl = {"routes": routes, "premium_routes": ["reasoning"]}
    kwargs = dict(policy=lambda: None, claude_features=bundle.claude_record, data_dir=None,
                  classifier_route="classifier", offload_route="offload", ledger=None,
                  compaction=lambda: {}, declaration=lambda: decl, apply=True)
    monkeypatch.delenv("OFFLOAD_FAST_PATH_ROUTE", raising=False)
    wiring = OffloadWiring(**kwargs)
    calls = []

    async def run_route(route, payload, headers, dialect, **metadata):
        calls.append((route, payload["model"], metadata["offload_handoff"]))
        return JSONResponse({"type": "message", "content": [{"type": "text", "text": "Done"}]})

    async def exercise():
        try:
            payload = {"model": "subagent", "max_tokens": 64, "system": "Report progress accurately.",
                       "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
                       "messages": [{"role": "user", "content": prompt}]}
            response = await wiring.handle(payload=payload, headers={"x-claude-code-request-class": "auxiliary"},
                                           body_bytes=len(json.dumps(payload)), run_route=run_route)
            assert response is not None and response.status_code == 200, wiring._journal.recent()
        finally:
            await wiring.stop()

    asyncio.run(exercise())
    assert calls == [("auxiliary-fast", "auxiliary-fast", True)]
    assert wiring._fast_route_for({"routes": {"general-fast": []}}) == "general-fast"
    assert wiring._fast_route_for({"routes": {}}) is None
    monkeypatch.setenv("OFFLOAD_FAST_PATH_ROUTE", " general-fast ")
    assert OffloadWiring(**kwargs)._fast_route_for(decl) == "general-fast"
    assert OffloadWiring(**kwargs, fast_path_route="auxiliary-fast")._fast_route_for(decl) == "auxiliary-fast"


LEGACY_ROOT = os.environ.get("MP_PARITY_LEGACY_ROOT")


@pytest.mark.skipif(not LEGACY_ROOT, reason="MP_PARITY_LEGACY_ROOT not set")
def test_parity_live_feature_records_are_readable() -> None:
    settings = Path(LEGACY_ROOT) / "docker" / "settings"
    raw = {name: (settings / name).read_bytes() for name in (
        "claude-code-features.json", "codex-features.json", "agy-features.json", "subagent-policy.json",
        "decision-policy.json")}
    bundle = load_plugin_bundle(
        claude_features_path=settings / "claude-code-features.json",
        codex_features_path=settings / "codex-features.json", agy_features_path=settings / "agy-features.json",
        subagent_policy_path=settings / "subagent-policy.json", decision_policy_path=settings / "decision-policy.json")
    record = bundle.claude_record()
    assert record is not None and record["mechanism"] == CC.VERSION
    assert record["features"]["auto_mode"]["match"] == "system_prefix"
    assert record["features"]["subagent_prompts"]["match"] == "prefix_list"
    assert record["features"]["peer_wrappers"]["match"] == "exact_set"
    assert "agent_summary" in record["fast_path"]
    summary = record["features"]["agent_summary"]
    opening, closing = summary["requires"]
    recognized = CC.recognize({"messages": [{"role": "user", "content": f"Describe the agent's {opening}\n\n{closing}"}]},
                              features=record, headers={"x-claude-code-request-class": "auxiliary"})
    assert recognized["shape"] == "agent_summary" and CC.fast_path_allowed(recognized, accept_auxiliary=True)[0]
    views = bundle.routes_views()
    assert views["automode"]["providers"]["codex_guardian"]["verified"] in (True, False)
    assert views["subagent_policy"]["config"]["fallback_when_main_unknown"]
    assert codex.validate_definitions(json.loads(raw["codex-features.json"]))["client"] == "codex"
    assert all((settings / name).read_bytes() == data for name, data in raw.items())
