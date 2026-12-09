"""Hot-reloaded bridge policy: provider order and model lists live only in the policy file."""

from __future__ import annotations

import copy
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import RootModel, model_validator

from mpcore.resource import ManifestError, ResourceSpec, SnapshotLoader

# Structural defaults only: every model list is empty. A list in the file (including an explicit
# empty list) replaces the default; an empty list makes that stage try no model and say so.
DEFAULT_POLICY: dict[str, Any] = {
    "grounding": {
        "order": ["aistudio", "gcp", "searxng"],
        "aistudio_models": [],
        "gcp_models": [],
        "aistudio_max_attempts": 3,
        "aistudio_timeout_s": 15.0,
        "gcp_timeout_s": 20.0,
        "redirect_timeout_s": 5.0,
    },
    "embed": {
        "backend": "online",
        "online_models": [],
        "fallback_lexical": True,
        "batch_size": 32,
        "timeout_s": 25.0,
    },
    "rerank": {
        "enabled": True,
        "provider": "google",
        "order": ["aistudio", "antigravity", "gcp"],
        "aistudio_models": [],
        "antigravity_models": [],
        "gcp_models": [],
        "max_candidates": 25,
        "timeout_s": 15.0,
        "err_cooldown_s": 180.0,
        "quota_cooldown_s": 1800.0,
    },
}
_STRING_LISTS = {
    "grounding": ("order", "aistudio_models", "gcp_models"),
    "embed": ("online_models",),
    "rerank": ("order", "aistudio_models", "antigravity_models", "gcp_models"),
}


def validate_policy(doc: Any) -> tuple[bool, str | None]:
    """Check the policy document shape; returns (valid, error code)."""
    if not isinstance(doc, dict):
        return False, "policy_not_object"
    for section, fields in _STRING_LISTS.items():
        if section not in doc:
            continue
        value = doc[section]
        if not isinstance(value, dict):
            return False, f"{section}_not_object"
        for name in fields:
            if name in value and (not isinstance(value[name], list)
                                  or not all(isinstance(item, str) for item in value[name])):
                return False, f"{section}_{name}_must_be_list_of_str"
    return True, None


def merge_policy(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge a policy document over defaults; `_`-prefixed keys are comments, None keeps the default."""
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if key.startswith("_"):
            continue
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge_policy(merged[key], value)
        elif isinstance(value, list):
            merged[key] = list(value)
        elif value is not None:
            merged[key] = value
    return merged


class _PolicyDocument(RootModel[dict[str, Any]]):
    @model_validator(mode="after")
    def _check(self) -> _PolicyDocument:
        valid, error = validate_policy(self.root)
        if not valid:
            raise ValueError(error or "invalid_policy_schema")
        return self


class PolicyStore:
    """Serve the merged policy, re-reading at most once per interval and keeping the last good document."""

    def __init__(self, path: Path, *, check_interval: float = 1.0,
                 clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self._loader = SnapshotLoader(ResourceSpec(path=self.path, codec="json", schema=_PolicyDocument,
                                                   reload_policy="last_good"))
        self._interval = check_interval
        self._clock = clock
        self._wall = wall
        self._lock = threading.Lock()
        self._checked = -float("inf")
        self._doc: dict[str, Any] | None = None
        self._error: str | None = None
        self._digest = ""
        self._loaded_at = 0.0
        self._last_good = False

    def load(self) -> tuple[dict[str, Any], str | None]:
        """Return (merged policy, error code or None)."""
        with self._lock:
            now = self._clock()
            if self._doc is not None and now - self._checked < self._interval:
                return self._doc, self._error
            self._checked = now
            try:
                revision = self._loader.load()
            except ManifestError as exc:
                missing = "missing" in str(exc)
                self._doc = merge_policy(DEFAULT_POLICY, {})
                self._error = "policy_file_missing_using_defaults" if missing else f"policy_parse_error:{exc}"
                self._last_good = False
                self._digest = ""
                return self._doc, self._error
            if revision.status == "last_good_degraded":
                if self._digest != revision.digest or self._doc is None:
                    self._doc = merge_policy(DEFAULT_POLICY, revision.value.root)
                self._error = ("policy_file_unreadable_serving_last_good" if "missing" in (revision.error or "")
                               else f"policy_parse_error:{revision.error}")
                self._last_good = True
                return self._doc, self._error
            if revision.digest != self._digest or self._doc is None:
                self._doc = merge_policy(DEFAULT_POLICY, revision.value.root)
                self._digest = revision.digest
                self._loaded_at = self._wall()
            self._error = None
            self._last_good = False
            return self._doc, None

    def get(self) -> dict[str, Any]:
        return self.load()[0]

    def status(self) -> dict[str, Any]:
        """Path, content digest, load time, current error and whether the last good document is served."""
        _, error = self.load()
        with self._lock:
            return {"path": str(self.path), "sha256": self._digest, "loaded_at": self._loaded_at, "error": error,
                    "serving_last_good": self._last_good}
