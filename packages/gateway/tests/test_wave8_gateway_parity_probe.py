"""Parity probes against the frozen legacy configuration (read-only; skipped unless MP_PARITY_LEGACY_ROOT is set).

The legacy route cooking, effort lookup and policy validators are extracted from the legacy
sources by AST (never imported, never modified) and compared with the gateway's results on
the unchanged live files.
"""

from __future__ import annotations

import ast
import copy
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from mpgateway.client_gate import ClientBaseline
from mpgateway.config import CLIENT_EFFORT_TIERS, GatewayConfigLoader, resolve_effort
from mpgateway.context import (
    compaction_document, context_budget, effective_compaction, overrides_document, record_document,
    validate_compaction, validate_overrides,
)

ROOT = os.environ.get("MP_PARITY_LEGACY_ROOT")
pytestmark = pytest.mark.skipif(not ROOT, reason="MP_PARITY_LEGACY_ROOT is not set")
SHIM_NAMES = {
    "_safe_name", "_species_of", "_suffix_of", "_valid_effort_value", "_normalize_tier", "_resolve_effort",
    "_cook_routes", "_freeze", "_immutable", "_route_entries", "_all_route_candidates", "_visible_models",
    "_FrozenDict", "_FrozenList",
}


def _extract(path: Path, names: set[str], prefixes: tuple[str, ...] = ()) -> dict[str, Any]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    body = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names:
            body.append(node)
        elif isinstance(node, ast.Assign) and any(getattr(t, "id", "").startswith(prefixes) for t in node.targets):
            body.append(node)
    namespace: dict[str, Any] = {"re": re, "os": os, "Any": Any, "copy": copy, "json": json, "time": time,
                                 "threading": threading, "Path": Path}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)  # noqa: S102
    return namespace


@pytest.fixture(scope="module")
def legacy() -> dict[str, Any]:
    shim = Path(ROOT) / "docker" / "uniclaudeproxy" / "route_shim.py"
    ns = _extract(shim, SHIM_NAMES, ("CLIENT_EFFORT", "CPA_EFFORT", "EFFORT_"))
    ns["EFFORT_ROUTING_ENABLED"] = True
    return ns


@pytest.fixture(scope="module")
def settings() -> Path:
    return Path(ROOT) / "docker" / "settings"


def test_live_routes_resolve_the_same_candidates_as_legacy(legacy: dict[str, Any], settings: Path) -> None:
    raw = yaml.safe_load((settings / "routes.yaml").read_text(encoding="utf-8"))
    cooked = legacy["_cook_routes"](raw)
    table = GatewayConfigLoader(settings / "routes.yaml", upstream_base_url="http://upstream.invalid/v1",
                                upstream_secret_ref_name="UPSTREAM_KEY").table()
    names = list(raw["routes"]) + list(raw.get("fallbacks") or {}) + list(raw.get("aliases") or {})
    for name in names:
        expected = legacy["_all_route_candidates"](cooked, name)
        assert [cand for _, cand in table.expand(name)] == expected, name
    assert table.visible_models() == legacy["_visible_models"](cooked)
    for name in raw.get("direct") or {}:
        assert [cand for _, cand in table.expand(name)] == legacy["_all_route_candidates"](cooked, name)
        assert table.candidate_spec(name, name).direct
    assert table.search_route() == raw["search"]["route"]


def test_live_effort_tables_resolve_identically(legacy: dict[str, Any], settings: Path) -> None:
    raw = yaml.safe_load((settings / "routes.yaml").read_text(encoding="utf-8"))
    table = GatewayConfigLoader(settings / "routes.yaml", upstream_base_url="http://upstream.invalid/v1").table()
    checked = 0
    for route, members in raw["routes"].items():
        for member in members:
            for tier in (*CLIENT_EFFORT_TIERS, None, "bogus"):
                assert resolve_effort(tier, member) == legacy["_resolve_effort"](tier, member)
                checked += 1
            key = legacy["_safe_name"](legacy["_species_of"](member["upstream"]))
            spec = table.candidate_spec(route, key)
            assert spec is not None and spec.provider == member["provider"]
            assert spec.channel == member["upstream"].split("/", 1)[0].lower()
            if "image" in member:
                assert spec.supports_image is bool(member["image"])
    assert checked > 0


def test_live_policy_and_feature_files_load_with_legacy_semantics(settings: Path) -> None:
    legacy_compaction = _extract(Path(ROOT) / "docker" / "uniclaudeproxy" / "compaction.py",
                                 {"validate", "effective", "_trigger", "_flag", "Invalid"},
                                 ("TRIGGER_", "DEFAULTS", "_ROUTE_FIELDS"))
    doc = json.loads((settings / "compaction.json").read_text(encoding="utf-8"))
    assert validate_compaction(doc) == legacy_compaction["validate"](doc)
    loaded = compaction_document(settings / "compaction.json")
    assert loaded.get() == legacy_compaction["validate"](doc) and loaded.status()["status"] == "current"
    for route in (None, "high-reasoning", "subagent"):
        assert effective_compaction(loaded.get(), route) == legacy_compaction["effective"](loaded.get(), route)
    legacy_context = _extract(Path(ROOT) / "docker" / "uniclaudeproxy" / "model_context.py",
                              {"validate_overrides", "budget", "species", "Invalid", "validate"},
                              ("_OVERRIDE", "MAX_BUDGET", "_NOTE_MAX", "_SUFFIX"))
    overrides = json.loads((settings / "model-context-overrides.json").read_text(encoding="utf-8"))
    assert validate_overrides(overrides) == legacy_context["validate_overrides"](overrides)
    hot = overrides_document(settings / "model-context-overrides.json")
    for upstream in list(overrides["overrides"])[:50] + ["unknown/none(high)"]:
        assert context_budget(hot.get(), upstream + "(xhigh)") == legacy_context["budget"](overrides, upstream + "(xhigh)")[0]
    record = record_document(settings / "model-context.json")
    assert record.get() is not None and record.status()["status"] == "current"
    assert ClientBaseline(settings / "claude-baseline.json").usable()
    for name in ("claude-code-features.json", "agy-features.json", "codex-features.json"):
        assert isinstance(json.loads((settings / name).read_text(encoding="utf-8")), dict)
