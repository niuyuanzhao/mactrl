"""File-IPC wire protocol between the Rime Lua clients and the rerank helper.

Requests are written by ``lua/generative_processor.lua`` (backtick trigger) and
``lua/context_rerank_filter.lua``. Responses must stay compact JSON with
unescaped non-ASCII text: the Lua side locates fields by literal markers such as
``"request_id":"`` and decodes only a subset of JSON escapes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import math
from typing import Any

MAX_REQUEST_BYTES = 256 * 1024
_FIELD_SEPARATOR = "\x1f"


def _utf8_text(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"Rerank request field {field!r} must be a string.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"Rerank request field {field!r} must not contain lone UTF-16 surrogates.") from exc
    return value


def _text_list(value: Any, field: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError(f"Rerank request field {field!r} must be a list of strings.")
    return tuple(_utf8_text(item, field) for item in value)


def _timeout_seconds(value: Any) -> float | None:
    """Convert positive finite ``response_timeout_ms`` to seconds; anything else means unspecified."""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        milliseconds = float(value)
    except ValueError:
        return None
    return milliseconds / 1000.0 if math.isfinite(milliseconds) and milliseconds > 0 else None


@dataclass(frozen=True)
class RerankRequest:
    """One validated helper request; ``response_timeout`` is the requester's wait in seconds."""

    request_id: str
    input: str
    context_before: str
    context_after: str
    candidates: tuple[str, ...]
    preedit_variants: tuple[str, ...] = ()
    response_timeout: float | None = None

    def with_context(self, context_before: str, context_after: str) -> RerankRequest:
        """Return a copy that carries a different scoring context."""
        return RerankRequest(
            self.request_id, self.input, context_before, context_after,
            self.candidates, self.preedit_variants, self.response_timeout,
        )


def fnv1a_hex(text: str) -> str:
    """32-bit FNV-1a over UTF-8 bytes, formatted like the Lua ``fnv1a`` helper."""
    digest = 2166136261
    for byte in text.encode("utf-8"):
        digest = ((digest ^ byte) * 16777619) & 0xFFFFFFFF
    return f"{digest:08x}"


def compute_query_id(input_code: str, context_before: str, context_after: str) -> str:
    """Query identity the Lua filter compares: input, before and after joined by U+001F."""
    return fnv1a_hex(_FIELD_SEPARATOR.join((input_code, context_before, context_after)))


def parse_request(raw: str | bytes) -> RerankRequest:
    """Parse a bounded UTF-8 JSON request; missing fields take the legacy empty defaults."""
    if isinstance(raw, bytes):
        if len(raw) > MAX_REQUEST_BYTES:
            raise ValueError(f"Rerank request exceeds {MAX_REQUEST_BYTES} bytes.")
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("Rerank request must be valid UTF-8.") from exc
    if not isinstance(raw, str):
        raise ValueError("Rerank request payload must be text.")
    try:
        encoded = raw.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("Rerank request must be valid UTF-8 without lone surrogates.") from exc
    if len(encoded) > MAX_REQUEST_BYTES:
        raise ValueError(f"Rerank request exceeds {MAX_REQUEST_BYTES} bytes.")
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("Rerank request is not valid JSON.") from exc
    if not isinstance(payload, dict):
        raise ValueError("Rerank request must be a JSON object.")
    return RerankRequest(
        request_id=_utf8_text(payload.get("request_id", ""), "request_id"),
        input=_utf8_text(payload.get("input", ""), "input"),
        context_before=_utf8_text(payload.get("context_before", ""), "context_before"),
        context_after=_utf8_text(payload.get("context_after", ""), "context_after"),
        candidates=_text_list(payload.get("candidates", []), "candidates"),
        preedit_variants=tuple(v for v in _text_list(payload.get("preedit_variants", []), "preedit_variants") if v),
        response_timeout=_timeout_seconds(payload.get("response_timeout_ms")),
    )


def build_response(
    request: RerankRequest, *, scoring_before: str, scoring_after: str,
    scores: Sequence[Any], ax_info: Mapping[str, Any], generated: str,
) -> dict[str, Any]:
    """Assemble the response in wire order, echoing the original context the Lua locked its query to.

    A candidate whose score is missing, non-numeric, or non-finite is dropped together with
    its score, so the Lua filter always sees equal-length ``candidates`` and ``scores``.
    """
    kept_candidates: list[str] = []
    kept_scores: list[float] = []
    for candidate, score in zip(request.candidates, scores):
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
            continue
        kept_candidates.append(candidate)
        kept_scores.append(float(score))
    return {
        "request_id": request.request_id,
        "query_id": compute_query_id(request.input, request.context_before, request.context_after),
        "input": request.input,
        "context_before": request.context_before,
        "context_after": request.context_after,
        "scoring_context_before": scoring_before,
        "scoring_context_after": scoring_after,
        "candidates": kept_candidates,
        "scores": kept_scores,
        "ax_info": dict(ax_info),
        "generated": generated,
    }


def encode_response(response: Mapping[str, Any]) -> bytes:
    """Compact UTF-8 JSON without ASCII escaping or NaN tokens, as the Lua decoders require."""
    return json.dumps(response, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
