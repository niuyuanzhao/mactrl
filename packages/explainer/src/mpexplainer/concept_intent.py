"""Concept auto-handoff intent gate: one small gateway call plus a strict verbatim-evidence parser.

The classifier only answers whether understanding a specific concept is the primary,
standalone goal of the human message. Acceptance requires a single raw JSON object with
``intent == "concept_explanation"``, a bounded ``concept`` and an ``evidence`` string that is
an exact substring of the human message; anything else keeps the answer in the session.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
from typing import Any

import httpx

INTENT_CLASSIFIER_SYSTEM_PROMPT = (
    "Determine whether understanding the definition, mechanism, theory, or "
    "relationship of a specific concept is the primary and standalone goal of "
    "the current user message (using any provided immediately preceding context "
    "only to resolve pronouns). When that goal is clear and standalone, return "
    'a single JSON object with keys "intent", "concept", and "evidence", where '
    '"intent" is "concept_explanation", "concept" names the specific concept, '
    'and "evidence" is a verbatim substring copied from the current user '
    'message. Otherwise return {"intent": "other"}.'
)
INTENT_CONCEPT_EXPLANATION = "concept_explanation"
REQUEST_CLASS = "concept-auto-classifier"
MAX_TOKENS = 256
TIMEOUT_S = 12.0
MAX_PROMPT_CHARS = 4000
MAX_PRIOR_CONTEXT_CHARS = 1200
MAX_CONCEPT_CHARS = 500
MAX_EVIDENCE_CHARS = 4000
_KEYS = frozenset({"intent", "concept", "evidence"})


@dataclass(frozen=True)
class IntentDecision:
    """Parse result: accepted with concept/evidence, or a stable ``intent_*`` reason code."""

    accepted: bool
    reason: str
    concept: str = ""
    evidence: str = ""


def build_intent_classifier_messages(prompt: str, *, prior_context: str = "") -> dict[str, str]:
    """Return the classifier system prompt and the tagged user payload."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("intent_empty_prompt")
    parts = []
    if prior_context:
        parts.append("<prior_context>\n" + prior_context + "\n</prior_context>")
    parts.append("<current_user_message>\n" + prompt + "\n</current_user_message>")
    return {"system": INTENT_CLASSIFIER_SYSTEM_PROMPT, "user": "\n\n".join(parts)}


def _strict_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate key")
        obj[key] = value
    return obj


def _reject_constant(_token: str) -> Any:
    raise ValueError("non-finite constant")


def parse_concept_intent(raw_output: Any, *, original_prompt: str, prior_context: str = "") -> IntentDecision:
    """Validate classifier output strictly; evidence must be a verbatim substring of the prompt."""
    if not isinstance(original_prompt, str) or not original_prompt.strip() or "\x00" in original_prompt:
        return IntentDecision(False, "intent_empty_prompt")
    if not isinstance(raw_output, str):
        return IntentDecision(False, "intent_invalid_field_type")
    text = raw_output.strip()
    if not text:
        return IntentDecision(False, "intent_empty_output")
    if text.startswith("```") or text.endswith("```") or not (text.startswith("{") and text.endswith("}")):
        try:
            probe = json.loads(text, object_pairs_hook=_strict_pairs, parse_constant=_reject_constant)
        except ValueError:
            return IntentDecision(False, "intent_wrapped_or_prose")
        return IntentDecision(False, "intent_not_object" if not isinstance(probe, dict) else "intent_wrapped_or_prose")
    try:
        parsed = json.loads(text, object_pairs_hook=_strict_pairs, parse_constant=_reject_constant)
    except ValueError:
        return IntentDecision(False, "intent_invalid_json")
    if not isinstance(parsed, dict):
        return IntentDecision(False, "intent_not_object")
    if set(parsed) - _KEYS:
        return IntentDecision(False, "intent_unknown_keys")
    if "intent" not in parsed:
        return IntentDecision(False, "intent_missing_keys")
    if not isinstance(parsed["intent"], str) or any(
        key in parsed and not isinstance(parsed[key], str) for key in ("concept", "evidence")
    ):
        return IntentDecision(False, "intent_invalid_field_type")
    if parsed["intent"] != INTENT_CONCEPT_EXPLANATION:
        return IntentDecision(False, "intent_not_concept_explanation")
    if not _KEYS.issubset(parsed):
        return IntentDecision(False, "intent_missing_keys")
    concept = parsed["concept"].strip()
    evidence = parsed["evidence"]
    if not concept or "\x00" in concept:
        return IntentDecision(False, "intent_empty_concept")
    if len(concept) > MAX_CONCEPT_CHARS:
        return IntentDecision(False, "intent_concept_too_long")
    if not evidence.strip() or "\x00" in evidence:
        return IntentDecision(False, "intent_empty_evidence")
    if len(evidence) > MAX_EVIDENCE_CHARS:
        return IntentDecision(False, "intent_evidence_too_long")
    if not any(ch.isalnum() for ch in evidence):
        return IntentDecision(False, "intent_evidence_no_content")
    if evidence not in original_prompt:
        if prior_context and evidence in prior_context:
            return IntentDecision(False, "intent_evidence_only_in_prior_context")
        return IntentDecision(False, "intent_evidence_not_in_prompt")
    return IntentDecision(True, "intent_accepted", concept, evidence)


PostFn = Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]]


def _http_post(url: str, headers: dict[str, str], payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
    response = httpx.post(url, headers=headers, json=payload, timeout=timeout_s)
    if response.status_code != 200:
        raise RuntimeError(f"http_{response.status_code}")
    data = response.json()
    if not isinstance(data, dict):
        raise RuntimeError("invalid_response")
    return data


class ConceptIntentClassifier:
    """Single Anthropic Messages call (256 tokens) to the gateway for the concept intent gate."""

    def __init__(self, url: str, *, model: str, token_fn: Callable[[], str | None], post: PostFn = _http_post) -> None:
        self._url = url
        self._model = model
        self._token_fn = token_fn
        self._post = post

    def classify(self, prompt: str, *, prior_context: str = "") -> tuple[str, str | IntentDecision]:
        """Return ``("ok", IntentDecision)`` or ``("classifier_error", reason)`` without raising."""
        messages = build_intent_classifier_messages(prompt, prior_context=prior_context)
        headers = {
            "content-type": "application/json",
            "anthropic-version": "2023-06-01",
            "x-claude-code-session-id": "explain:concept-auto",
            "x-claude-code-request-class": REQUEST_CLASS,
        }
        token = self._token_fn()
        if token:
            headers["x-api-key"] = token
            headers["authorization"] = f"Bearer {token}"
        payload = {"model": self._model, "max_tokens": MAX_TOKENS, "system": messages["system"],
                   "messages": [{"role": "user", "content": messages["user"]}]}
        try:
            data = self._post(self._url, headers, payload, TIMEOUT_S)
        except (httpx.HTTPError, RuntimeError, ValueError):
            return "classifier_error", "classifier_unavailable"
        blocks = data.get("content") if isinstance(data.get("content"), list) else []
        if any(isinstance(b, dict) and b.get("type") == "tool_use" for b in blocks) or data.get("stop_reason") in (
            "max_tokens", "tool_use", "pause_turn", "refusal",
        ):
            return "classifier_error", "classifier_unavailable"
        text = "".join(str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
        if not text.strip():
            return "classifier_error", "classifier_unavailable"
        return "ok", parse_concept_intent(text, original_prompt=prompt, prior_context=prior_context)
