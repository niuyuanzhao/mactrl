"""Subagent tier policy and decision policy: validation, resolver table, session store, parity probes."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from mpgateway_offload import decisions as D
from mpgateway_offload import subagent as S

# Synthetic policy with invented tier names, same shape as the deployed document,
# including a fallback that is not itself a ranked tier.
POLICY = {
    "_comment": "synthetic fixture",
    "version": 1,
    "enabled": True,
    "mode": "follow_main",
    "subagent_pool_routes": ["pool-low", "pool-high"],
    "route_by_main": {"tier-top": "pool-high", "tier-mid": "pool-low", "tier-two": "tier-two",
                      "tier-one": "tier-one"},
    "fallback_when_main_unknown": "pool-low",
    "cap_explicit_model": True,
    "tier_order": ["tier-one", "tier-two", "tier-mid", "tier-top"],
}
AVAILABLE = {"pool-low", "pool-high", "tier-one", "tier-two", "tier-mid", "tier-top", "offload"}

# (mode, requested, parent, available, expected) derived from the legacy resolver tests.
RESOLVE_TABLE = [
    ("follow_main", "pool-low", "tier-top", AVAILABLE, ("pool-high", "followed")),
    ("follow_main", "pool-high", "tier-top", AVAILABLE, ("pool-high", "unchanged")),
    ("follow_main", "pool-high", "tier-mid", AVAILABLE, ("pool-low", "followed")),
    ("follow_main", "pool-low", "tier-mid", AVAILABLE, ("pool-low", "unchanged")),
    ("follow_main", "pool-low", "tier-two", AVAILABLE, ("tier-two", "followed")),
    ("follow_main", "pool-low", "tier-one", AVAILABLE, ("tier-one", "followed")),
    ("follow_main", "pool-low[1M]", "tier-top[1M]", AVAILABLE, ("pool-high", "followed")),
    ("cap_only", "pool-low", "tier-top", AVAILABLE, ("pool-low", "unchanged")),
    ("cap_only", "pool-high", "tier-mid", AVAILABLE, ("pool-low", "capped")),
    ("cap_only", "pool-high", None, AVAILABLE, ("pool-low", "unknown_main_fallback")),
    ("cap_only", "pool-low", None, AVAILABLE, ("pool-low", "unchanged")),
    ("follow_main", "pool-high", None, AVAILABLE, ("pool-low", "unknown_main_fallback")),
    ("follow_main", "pool-low", None, AVAILABLE, ("pool-low", "unchanged")),
    ("follow_main", "pool-high", "unmapped-tier", AVAILABLE, ("pool-low", "unknown_main_fallback")),
    ("follow_main", "tier-top", "tier-mid", AVAILABLE, ("tier-mid", "capped_explicit")),
    ("follow_main", "tier-one", "tier-mid", AVAILABLE, ("tier-one", "unchanged")),
    ("follow_main", "tier-mid", "tier-mid", AVAILABLE, ("tier-mid", "unchanged")),
    ("follow_main", "pool-low", "tier-top", AVAILABLE - {"pool-high"}, ("pool-low", "skipped_missing_route")),
    ("follow_main", "pool-high", None, AVAILABLE - {"pool-low"}, ("pool-high", "skipped_missing_route")),
    ("follow_main", "tier-top", "tier-mid", AVAILABLE - {"tier-mid"}, ("tier-top", "skipped_missing_route")),
]


def _policy(**changes):
    return S.validate_subagent_policy({**POLICY, **changes})


def test_validate_accepts_documented_shape_and_fills_defaults():
    assert S.validate_subagent_policy({}) == S.DEFAULT_SUBAGENT_POLICY
    normalized = _policy()
    assert "_comment" not in normalized and normalized["fallback_when_main_unknown"] == "pool-low"
    assert S.validate_subagent_policy(normalized) == normalized
    assert S.validate_subagent_policy({"tier_order": [" tier-one ", "tier-two"]})["tier_order"] == [
        "tier-one", "tier-two"]


@pytest.mark.parametrize("doc", [
    {"unknown": 1}, {"_comment": 3}, {"_comment": None}, {"version": 2}, {"version": True}, {"enabled": 1},
    {"mode": "sometimes"}, {"subagent_pool_routes": []}, {"subagent_pool_routes": ["a", "a"]},
    {"route_by_main": {}}, {"route_by_main": {"a": "bad name"}}, {"fallback_when_main_unknown": "-x"},
    {"cap_explicit_model": "yes"}, {"tier_order": ["x" * 65]}, [],
])
def test_validate_rejects_bad_documents(doc):
    with pytest.raises(ValidationError):
        S.validate_subagent_policy(doc)


@pytest.mark.parametrize(("mode", "requested", "parent", "available", "expected"), RESOLVE_TABLE)
def test_resolver_table(mode, requested, parent, available, expected):
    assert S.resolve(_policy(mode=mode), requested, parent_main=parent, available_routes=available) == expected


def test_disabled_off_and_uncapped_explicit():
    assert S.resolve(_policy(mode="off"), "pool-low", parent_main="tier-top") == ("pool-low", "disabled")
    assert S.resolve(_policy(enabled=False), "pool-high", parent_main="tier-mid") == ("pool-high", "disabled")
    assert S.resolve(_policy(cap_explicit_model=False), "tier-top", parent_main="tier-mid") == (
        "tier-top", "unchanged")
    assert S.tier_rank(_policy(), "pool-low") == 2 and S.tier_rank(_policy(), "pool-high") == 3
    assert S.tier_rank(_policy(), "unknown") is None


def test_session_store_persists_strips_suffix_and_expires(tmp_path: Path):
    writes: list[dict] = []

    class Writer:
        def __init__(self, path, snapshot):
            self.path, self.snapshot = path, snapshot

        def changed(self, *, strict=False):
            data = self.snapshot()
            writes.append(data)
            self.path.write_text(json.dumps(data))
            return len(writes)

        def start(self):
            return True

        def stop(self, timeout=3.0):
            return True

        def status(self):
            return {"persisted": True, "running": False, "pending": False}

    now = [1_000_000.0]
    path = tmp_path / "session-main-routes.json"
    store = S.SessionMainStore(path, writer_factory=Writer, clock=lambda: now[0])
    policy = _policy()
    assert store.observe_main("sess-a", "tier-top[1M]", policy)
    assert store.observe_main("sess-b", "tier-mid[200k]", policy)
    assert not store.observe_main("sess-c", "pool-low", policy)
    assert not store.observe_main("sess-c", "offload", policy)
    assert store.observe_main("sess-a", "tier-top", policy)
    assert len(writes) == 2, "unchanged observation must not rewrite the store"
    store.note("followed")
    assert store.status() == {"sessions": 2, "by_main": {"tier-top": 1, "tier-mid": 1},
                              "counts": {**{a: 0 for a in S.ACTIONS}, "followed": 1}}
    disk = json.loads(path.read_text())
    assert disk["version"] == 1 and disk["sessions"]["sess-a"]["route"] == "tier-top"
    reloaded = S.SessionMainStore(path, clock=lambda: now[0])
    assert reloaded.get_main("sess-a") == "tier-top" and reloaded.get_main("sess-c") is None
    now[0] += S.SessionMainStore.TTL_SECONDS + 1
    assert reloaded.get_main("sess-a") is None


def test_session_store_ignores_corrupt_file(tmp_path: Path):
    path = tmp_path / "s.json"
    path.write_text("{not json")
    assert S.SessionMainStore(path).status()["sessions"] == 0
    path.write_text(json.dumps({"sessions": {"k": {"route": "tier-top", "ts": True}}}))
    assert S.SessionMainStore(path).status()["sessions"] == 0


DECISION_DOC = {
    "_comment": "synthetic fixture",
    "version": 1, "enabled": True, "model": "decision-model-x", "priority_order": ["aistudio", "bifrost"],
    "aistudio": {"enabled": True, "url": "http://decisions.invalid:2048/v1beta/decisions", "timeout_s": 3,
                 "connect_timeout_s": 2.0, "err_cooldown_s": 15.0, "quota_cooldown_min_s": 5.0,
                 "quota_cooldown_max_s": 60.0},
    "bifrost": {"enabled": False, "url": "https://bifrost.invalid/genai/v1beta/decisions"},
    "limits": {"max_decision_chars": 540000, "max_automode_user_chars": 520000, "max_automode_full_chars": 580000},
    "offload_gate": {"direct_offload_enabled": True, "max_new_judgment": 0.35},
    "native_block": {"priority_order": ["bifrost"], "stage2_allow_max_risk": 0.2},
    "yolonot_systemone": {"decision_may": ["allow", "ask"], "bridge_timeout_s": 40.0, "yolonot_timeout_s": 15},
}


def test_decision_policy_sections_and_defaults():
    config = D.validate_decision_policy(DECISION_DOC)
    assert config["aistudio"]["timeout_s"] == 3.0 and isinstance(config["aistudio"]["timeout_s"], float)
    assert config["limits"]["max_input_tokens"] == 262144
    assert config["offload_gate"]["direct_offload_enabled"] is True
    assert config["native_block"]["priority_order"] == ["bifrost"]
    assert config["yolonot_systemone"]["bridge_timeout_s"] == 40.0
    assert config["yolonot_systemone"]["yolonot_timeout_s"] == 15
    assert D.validate_decision_policy({"limits": None})["limits"] == D.DEFAULT_DECISION_POLICY["limits"]
    assert D.validate_decision_policy({}) == D.DEFAULT_DECISION_POLICY


@pytest.mark.parametrize("doc", [
    {"extra": 1}, {"version": 2}, {"model": " "}, {"priority_order": ["aistudio", "aistudio"]},
    {"priority_order": ["other"]}, {"aistudio": {"url": "ftp://x"}}, {"aistudio": {"timeout_s": 31}},
    {"aistudio": {"quota_cooldown_min_s": 70, "quota_cooldown_max_s": 60}}, {"bifrost": {"unknown": 1}},
    {"limits": {"max_input_tokens": 10}}, {"offload_gate": {"enabled": "yes"}},
    {"native_block": {"stage2_allow_max_risk": 0.9, "stage2_block_min_risk": 0.5}},
    {"yolonot_systemone": {"decision_may": ["maybe"]}}, {"yolonot_systemone": {"bridge_timeout_s": 59}},
    {"yolonot_systemone": {"yolonot_timeout_s": 2.5}}, {"aistudio": []},
])
def test_decision_policy_rejects(doc):
    with pytest.raises(ValidationError):
        D.validate_decision_policy(doc)


LEGACY_ROOT = os.environ.get("MP_PARITY_LEGACY_ROOT")


@pytest.mark.skipif(not LEGACY_ROOT, reason="MP_PARITY_LEGACY_ROOT not set")
def test_parity_live_policies_load_with_legacy_semantics():
    settings = Path(LEGACY_ROOT) / "docker" / "settings"
    subagent_raw = (settings / "subagent-policy.json").read_bytes()
    decision_raw = (settings / "decision-policy.json").read_bytes()
    subagent = S.validate_subagent_policy(json.loads(subagent_raw))
    decision = D.validate_decision_policy(json.loads(decision_raw))
    pool = subagent["subagent_pool_routes"]
    fallback = subagent["fallback_when_main_unknown"]
    assert fallback not in subagent["tier_order"] or fallback in pool
    unknown = S.resolve(subagent, pool[-1], parent_main=None)
    assert unknown[0] in (fallback, pool[-1])
    for main, target in subagent["route_by_main"].items():
        routed = S.resolve(subagent, pool[0], parent_main=main)
        assert routed[0] in (target, pool[0])
    top, low = subagent["tier_order"][-1], subagent["tier_order"][0]
    assert S.resolve(subagent, top, parent_main=low) == (low, "capped_explicit")
    assert set(decision) == set(D.DEFAULT_DECISION_POLICY)
    assert (settings / "subagent-policy.json").read_bytes() == subagent_raw
    assert (settings / "decision-policy.json").read_bytes() == decision_raw
