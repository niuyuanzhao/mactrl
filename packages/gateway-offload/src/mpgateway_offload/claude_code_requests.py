"""Recognition of Claude Code request shapes from extracted client feature definitions.

Prompt signatures come from the installed client via ``mpgateway.features.claude`` into
``claude-code-features.json``. Request-time recognition
only reads that record (no binary scan) and carries an explicit trust level: a shape alone never
shortcuts classification without a verified call entry or explicit operator acceptance.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .offload_eval import Invalid, blocks, loads
from .offload_turn import locate_turn

VERSION = "claude-code-requests-v4"
TEXT = "shape_only_untrusted"
HINT = "hint_header_untrusted"
ENTRY = "verified_call_entry"
REQUEST_CLASS_HEADER = "x-claude-code-request-class"
HINT_HEADERS = (REQUEST_CLASS_HEADER, "x-claude-code-agent-type")
MATCHES = {"exact", "contains_all", "wraps_whole_text", "system_prefix", "prefix_list", "exact_set"}
QUEUED_USER_MARKERS = ("The user sent a new message while you were working:",)
REJECTION_MARKERS = ("The user doesn't want to proceed with this tool use",)
NOTIFICATION_BLOCKS = (("<task-notification>", "</task-notification>"),)
ABSENT = "anchor_absent_from_build"

RULES: dict[str, dict[str, Any]] = {
    "recap": {"rule": "module_string_constant", "anchor": 'forkLabel:"away_summary"',
              "reach": 4, "min_chars": 100},
    "narration": {"rule": "module_string_constant", "anchor": 'querySource:"narration"',
                  "reach": 4, "min_chars": 80},
    "rename": {"rule": "module_string_constant", "anchor": 'forkLabel:"rename"',
               "reach": 4, "min_chars": 100},
    "session_title": {"rule": "module_string_constant",
                      "anchor": 'querySource:"generate_session_title"',
                      "reach": 4, "min_chars": 1000},
    "tool_use_summary": {"rule": "module_string_constant",
                         "anchor": 'querySource:"tool_use_summary_generation"',
                         "reach": 4, "min_chars": 200},
    "prompt_suggestion": {"rule": "module_string_constant",
                          "anchor": 'forkLabel:"prompt_suggestion"',
                          "reach": 4, "min_chars": 400},
    "agent_summary": {"rule": "module_prompt_template", "anchor": 'forkLabel:"agent_summary"',
                      "reach": 4, "min_chars": 200},
    "monitor_event": {"rule": "notification_template", "anchor": 'mode:"task-notification"'},
    "auto_mode": {"rule": "system_template", "anchor": 'querySource:"auto_mode"',
                  "reach": 8, "min_chars": 20000, "prefix_chars": 240, "audit_requests": True},
    "injected_context": {"rule": "wrapper_pair",
                         "anchor": "function ?(e){return`${OPEN}\\n${e}\\n${CLOSE}`}"},
    "instructions_header": {"rule": "module_string_constant",
                            "anchor": 'case"memory":return"AutoMem"',
                            "reach": 4, "min_chars": 100},
    "cli_prefixes": {"rule": "string_constants", "anchor": ".hasAppendSystemPrompt",
                     "min_chars": 20, "min_count": 2},
    # Built-in subagent prompt identity openers (`source:"built-in"` objects with
    # `agentType` and `getSystemPrompt`). Extracted so downstream identity scrubbing
    # covers every built-in subagent automatically across upgrades.
    "subagent_prompts": {"rule": "subagent_prompts", "anchor": 'source:"built-in"',
                         "min_chars": 16, "brand_filter": True},
    # `# Environment` product-marketing bullet prefixes lifted from the
    # `latestModels` section renderer.
    "environment_bullets": {"rule": "environment_bullets", "anchor": ".latestModels",
                            "reach": 4, "min_chars": 20, "min_count": 2},
    # Peer-session & mid-turn queued-text wrapper headers and trailers lifted from
    # the inbound-message dispatcher carrying `lineage:"descendant"`.
    "peer_wrappers": {"rule": "peer_wrappers", "anchor": 'lineage:"descendant"'},
    # Runtime listing headers (agent types, deferred tools, skills) and built-in
    # brand-mentioning agent guide descriptions.
    "runtime_listings": {
        "rule": "runtime_listings",
        "anchor": 'case"agent_listing_delta":|case"deferred_tools_delta":|skill_listing:|source:"built-in"',
    },
}
# Read out of the client for another purpose; never reported as the request's shape.
NOT_SHAPES = {"instructions_header", "auto_mode", "cli_prefixes",
              "subagent_prompts", "environment_bullets", "peer_wrappers",
              "runtime_listings"}
PROTOCOLS = {"auto_mode", "cli_prefixes",
             "subagent_prompts", "environment_bullets", "peer_wrappers",
             "runtime_listings"}
_PROTOCOL_LIST_FIELDS = ("texts", "headers", "trailers", "agent_headers", "deferred_headers", "skill_headers")
_ONLY_WRAPPERS: dict[tuple[str, str], re.Pattern[str]] = {}


def load_signatures(path: Path | str) -> dict[str, Any]:
    """Read and validate a ``claude-code-features.json`` file from ``path``."""
    config = loads(Path(path).read_bytes())
    return validate_signatures(config)


def validate_signatures(config: Any) -> dict[str, Any]:
    """Validate a ``claude-code-features.json`` document (derived definitions plus authored ``fast_path``)."""
    if not isinstance(config, dict) or config.get("client") != "claude-code":
        raise Invalid("not_a_claude_code_signature_file")
    fast = config.get("fast_path", [])
    if not isinstance(fast, list) or any(not isinstance(f, str) or f not in RULES or f in NOT_SHAPES for f in fast):
        raise Invalid("fast_path_names_an_unknown_feature")
    block = config.get("extracted")
    if block is None:
        return config
    if not isinstance(block, dict):
        raise Invalid("invalid_extracted_block")
    features = block.get("features", {})
    protocols = block.get("protocols")
    if protocols is None:
        protocols = {}
    if not isinstance(protocols, dict):
        raise Invalid("invalid_protocol_definitions")
    if not isinstance(features, dict) or not (features or protocols):
        raise Invalid("extracted_block_has_no_features")
    for name, spec in {**features, **protocols}.items():
        if name not in RULES:
            if name in protocols:
                continue
            raise Invalid("extracted_feature_is_not_a_known_rule")
        if not isinstance(spec, dict) or spec.get("match") not in MATCHES:
            raise Invalid("invalid_feature_match")
        if not isinstance(spec.get("text"), str) or not spec["text"].strip():
            raise Invalid("invalid_feature_text")
        texts = spec.get("texts")
        if texts is not None and (not isinstance(texts, list) or not texts
                                  or not all(isinstance(t, str) and t.strip() for t in texts)):
            raise Invalid("invalid_feature_texts")
        if spec["match"] in {"prefix_list", "exact_set"} and not texts:
            raise Invalid("invalid_feature_texts")
        for list_field in _PROTOCOL_LIST_FIELDS[1:]:
            values = spec.get(list_field)
            if values is not None:
                if (not isinstance(values, list) or not values
                        or not all(isinstance(v, str) and v.strip() for v in values)):
                    raise Invalid(f"invalid_feature_{list_field}")
        if name == "peer_wrappers":
            if not spec.get("headers") or not spec.get("trailers"):
                raise Invalid("invalid_peer_wrappers")
        if name == "runtime_listings":
            if (not spec.get("agent_headers") or not spec.get("deferred_headers")
                    or not spec.get("skill_headers")):
                raise Invalid("invalid_runtime_listings")
        guides = spec.get("agent_guides")
        if guides is not None:
            if (not isinstance(guides, list)
                    or not all(isinstance(g, dict)
                               and isinstance(g.get("name"), str) and g["name"].strip()
                               and isinstance(g.get("description"), str) and g["description"].strip()
                               for g in guides)):
                raise Invalid("invalid_feature_agent_guides")
        requires = spec.get("requires", [])
        if not isinstance(requires, list) or not all(isinstance(r, str) and r for r in requires):
            raise Invalid("invalid_feature_requirement")
        if spec["match"] in {"contains_all", "wraps_whole_text"} and len(requires) != 2:
            raise Invalid("match_needs_an_open_and_close")
        contract = spec.get("request_contract")
        if contract is not None:
            if (name != "auto_mode" or not isinstance(contract, dict)
                    or contract.get("all_senders_accounted") is not True
                    or contract.get("layouts") != ["combined", "segmented"]
                    or not isinstance(contract.get("opening"), str)
                    or not contract["opening"].startswith("<")
                    or contract.get("closing") != contract["opening"].replace("<", "</", 1)
                    or any(type(contract.get(k)) is not int or contract[k] < 1
                           for k in ("emitters", "owners", "builders"))
                    or ("server_review_emitters" in contract
                        and (type(contract["server_review_emitters"]) is not int
                             or contract["server_review_emitters"] < 1))):
                raise Invalid("invalid_classifier_request_contract")
    return config


def _install_matches(block: Mapping[str, Any], check_install: bool = True) -> tuple[bool, str | None]:
    path = block.get("path")
    if not isinstance(path, str) or not path:
        return False, "never_extracted"
    if not check_install:
        return True, None
    try:
        stat = os.stat(path)
    except OSError:
        return False, "extracted_build_is_gone"
    if stat.st_size != block.get("bytes") or stat.st_mtime_ns != block.get("mtime_ns"):
        return False, "install_changed_since_last_sync"
    return True, None


def recorded(config: Any = None, *, path: Path | str | None = None, check_install: bool = True) -> dict[str, Any]:
    """Request-time view of ``claude-code-features.json`` (never scans a binary).

    Set ``check_install=False`` inside containers where the host install path is not mounted.
    """
    if config is None:
        if path is None:
            raise Invalid("missing_signatures_path")
        config = load_signatures(path)
    else:
        config = validate_signatures(config)
    block = config.get("extracted") or {}
    fresh, why = _install_matches(block, check_install)
    failed = block.get("failed") or {}
    features: dict[str, dict[str, Any]] = {}
    stale: list[str] = []
    definitions = {**(block.get("features") or {}), **(block.get("protocols") or {})}
    for name, spec in definitions.items():
        if name not in RULES:
            continue
        ok = bool(fresh and name not in failed)
        entry: dict[str, Any] = {"match": spec["match"], "text": spec["text"],
                                 "requires": list(spec.get("requires", [])), "verified": ok}
        for field in _PROTOCOL_LIST_FIELDS:
            if field in spec:
                entry[field] = list(spec[field])
        if "agent_guides" in spec:
            entry["agent_guides"] = [dict(guide) for guide in spec["agent_guides"]]
        if "request_contract" in spec:
            entry["request_contract"] = dict(spec["request_contract"])
        features[name] = entry
        if not ok:
            stale.append(name)
    return {"mechanism": VERSION, "features": features, "fast_path": list(config.get("fast_path", [])),
            "stale": sorted(stale),
            "unverified_reason": why or ("extraction_rule_failed" if failed else None),
            "verified_against": {"version": block.get("version"),
                                 "sha256": block.get("sha256"), "at": block.get("at")}}


def _current_outer_texts(request: dict[str, Any], wrappers: list[tuple[str, str]] = ()) -> tuple[list[str], dict[str, Any]]:
    turn = locate_turn(request, injected_wrappers=wrappers)
    return [entry["text"] for entry in turn["current_user_text"]], turn


def _appears_elsewhere(request: dict[str, Any], needle: str) -> int:
    hits = 0
    for message in request.get("messages") or []:
        for block in blocks(message.get("content")):
            if block.get("type") == "text" and needle in (block.get("text") or ""):
                hits += 1
            elif block.get("type") == "tool_result":
                for inner in blocks(block.get("content", "")):
                    if inner.get("type") == "text" and needle in (inner.get("text") or ""):
                        hits += 1
    return hits


def _wraps_whole_text(spec: Mapping[str, Any], text: str) -> bool:
    opening, closing = spec["requires"]
    key = (opening, closing)
    pattern = _ONLY_WRAPPERS.get(key)
    if pattern is None:
        pattern = re.compile(r"\A(?:" + re.escape(opening) + r"[\s\S]*?" + re.escape(closing) + r"\s*)+\Z")
        _ONLY_WRAPPERS[key] = pattern
    return bool(pattern.match(text.strip()))


def _matches(spec: Mapping[str, Any], text: str, *, name: str) -> bool:
    if spec["match"] == "wraps_whole_text":
        return _wraps_whole_text(spec, text)
    if spec["match"] == "exact":
        return text.strip() == spec["text"]
    if spec["match"] != "contains_all" or spec["text"] not in text:
        return False
    opening, closing = spec["requires"]
    if name == "agent_summary":
        prompt = text.strip()
        for prefix, suffix in (("Describe your ", " Do not use tools."), ("Describe the agent's ", "")):
            head = prefix + opening + suffix
            if not (prompt.startswith(head + "\n") and prompt.endswith("\n" + closing)):
                continue
            # The only variable prose between the extracted anchors is a single Previous line.
            middle = prompt[len(head):-len(closing)].strip()
            return not middle or (len(middle.splitlines()) == 1 and middle.startswith("Previous: ")
                                  and middle.endswith((" - say something NEW.", " — say something NEW.")))
        return False
    start = text.find(opening)
    return start != -1 and text.find(closing, start + len(opening)) != -1


def recognize(request: dict[str, Any], *, features: Mapping[str, Any],
              headers: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Identify an observed client feature shape in the current outer turn and report its trust level."""
    if features.get("mechanism") != VERSION:
        raise Invalid("unknown_signature_mechanism")
    spec = features["features"].get("injected_context") or {}
    pair = spec.get("requires") or []
    wrappers = [tuple(pair)] if len(pair) == 2 and spec.get("verified") else []
    texts, turn = _current_outer_texts(request, wrappers)
    notes: list[str] = []
    shape: str | None = None
    for name, fspec in features["features"].items():
        if name in NOT_SHAPES:
            continue
        if any(_matches(fspec, text, name=name) for text in texts):
            shape = name
            if not fspec["verified"]:
                notes.append("definition_not_verified_for_installed_build")
            if fspec["match"] == "exact":
                outside = _appears_elsewhere(request, fspec["text"]) - sum(
                    1 for text in texts if fspec["text"] in text)
                if outside > 0:
                    notes.append("text_also_present_outside_current_turn")
            break
    hints = ({k.lower(): v for k, v in headers.items() if k.lower() in HINT_HEADERS} if headers else {})
    trust = TEXT
    if shape and hints:
        trust = HINT
        notes.append("hint_headers_are_client_supplied_and_gated_upstream")
    return {"mechanism": VERSION, "shape": shape, "trust": trust, "turn_kind": turn["kind"],
            "hints": hints, "notes": notes, "verified_against": dict(features["verified_against"]),
            "unverified_reason": features.get("unverified_reason"),
            "fast_path": list(features["fast_path"]), "query_source_is_internal": "away_summary",
            "provenance_limit": "Shape recognised in the body; no authenticated origin."}


def fast_path_allowed(record: Mapping[str, Any], *, entry_proof: Mapping[str, Any] | None = None,
                      accept_verified: bool = False, accept_auxiliary: bool = False) -> tuple[bool, str]:
    """Whether an observed feature shape may shortcut classification (fails closed when unverified)."""
    if record.get("mechanism") != VERSION:
        raise Invalid("unknown_signature_mechanism")
    if entry_proof is not None and (entry_proof.get("trust") != ENTRY
                                    or entry_proof.get("shape") != record.get("shape")):
        raise Invalid("invalid_entry_proof")
    if not record.get("shape"):
        return False, "no_recognised_shape"
    if record["shape"] not in record["fast_path"]:
        return False, "shape_is_source_information_only"
    notes = record.get("notes") or ()
    if "definition_not_verified_for_installed_build" in notes:
        return False, record.get("unverified_reason") or "signature_not_verified"
    if "text_also_present_outside_current_turn" in notes:
        return False, "ambiguous_text_location"
    if entry_proof is not None:
        return True, "verified_call_entry"
    if accept_verified:
        return True, "operator_accepts_verified_features"
    if accept_auxiliary:
        hints = record.get("hints") or {}
        if str(hints.get(REQUEST_CLASS_HEADER) or "").strip().lower() == "auxiliary":
            return True, "auxiliary_header_and_verified_feature"
        return False, "auxiliary_request_class_required"
    return False, "text_shape_is_not_authentication"


def describe(features: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Static summary of loaded feature definitions and explicit provenance limits."""
    return {"mechanism": VERSION,
            "verified_against": dict(features["verified_against"]) if features else None,
            "stale": list(features["stale"]) if features else None,
            "recognises": sorted(features["features"]) if features else [],
            "unverified": ["real outbound capture of either feature",
                           "request-class hint headers on the wire",
                           "any authenticated per-request origin"]}
