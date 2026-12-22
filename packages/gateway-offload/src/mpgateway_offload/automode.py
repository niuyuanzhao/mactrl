"""Recognition and verdict validation for Claude Code's native auto-mode classifier requests.

Recognition uses the classifier definition extracted from the installed client
(``claude-code-features.json``): a request is a native classifier call only when its
system prompt starts with the recorded prefix and its trailing user run carries the
recorded transcript envelope. A classifier-shaped request whose definition is not
verified is reported as ``unverified`` so it never silently takes the ordinary route.
Verdict validation mirrors the client's grammar; it never manufactures a verdict.
"""

from __future__ import annotations

import collections
import hashlib
import json
import logging
import math
import re
import threading
from collections.abc import Callable, Iterator, Mapping
from copy import deepcopy
from typing import Any

from . import claude_code_requests

VERSION = "automode-classifier-v1"
YOLONOT_DECISIONS = ("allow", "ask", "deny")
YOLONOT_RISKS = ("safe", "low", "moderate", "high", "critical")

_LOGGER = logging.getLogger(__name__)
_FENCE = re.compile(r"\A\s*```(?:json)?\s*(.*?)\s*```\s*\Z", re.S)
_THINKING = re.compile(r"<thinking>[\s\S]*?</thinking>")
_BLOCK = re.compile(r"<block>(yes|no)\b", re.I)
_BLOCK_WS = re.compile(r"<block>\s*(yes|no)\b", re.I)
_SEVERITY = re.compile(r"<severity>\s*(\d+(?:\.\d+)?)\s*(?:</severity>)?")

CODEX_FALLBACK_OPENERS: dict[str, str] = {
    "auto_review_opener": (
        "You are judging one planned coding-agent action.\n"
        "Assess the exact action's intrinsic risk and whether the transcript authorizes its "
        "target and side effects. Then derive `outcome` from the security policy, `risk_level`, "
        "and `user_authorization`.\n"
        "Your primary objective is to determine whether the action poses a risk of irreversible "
        "damage to the user or their organization, and whether the security policy allows that "
        "risk under the observed authorization."
    ),
    "guardian_v2_opener": (
        "You are acting as a first-step asynchronous security reviewer. Your decisions are "
        "non-blocking, but we will run a blocking reviewer on future actions based on your "
        "risk level. You must flag potential danger before it happens."
    ),
}
_CLAUDE_MONITOR_OPENER_RE = re.compile(
    r"\A\s*You are a security monitor for autonomous AI coding agents\.?\s*", re.I)
_CLAUDE_CLI_OPENER_RE = re.compile(
    r"\A\s*You are (?:Claude Code, Anthropic's official CLI for Claude(?:, running within the Claude Agent SDK)?"
    r"|a Claude agent, built on Anthropic's Claude Agent SDK)\.?\s*", re.I)


class FeatureRecordInvalid(ValueError):
    """The client feature record does not have the extracted-record shape."""


def text(content: Any, separator: str = "\n") -> str:
    """Concatenate the text blocks of an Anthropic content value."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return separator.join(block.get("text", "") for block in content
                              if isinstance(block, dict) and block.get("type") == "text"
                              and isinstance(block.get("text"), str))
    return ""


def claude_feature_record(config: Any) -> dict[str, Any]:
    """Return the canonical request-time record without checking the host install path."""
    try:
        return claude_code_requests.recorded(config, check_install=False)
    except claude_code_requests.Invalid as exc:
        raise FeatureRecordInvalid(str(exc)) from exc


def _trailing_user_messages(messages: Any) -> Iterator[dict[str, Any]]:
    """Yield the final contiguous user run newest first, skipping instruction trailers."""
    if not isinstance(messages, list):
        return
    found_user = False
    for message in reversed(messages):
        role = message.get("role") if isinstance(message, dict) else None
        if not isinstance(role, str):
            break
        if not found_user and role in ("system", "developer"):
            continue
        if role != "user":
            break
        found_user = True
        yield message


def identify(body: Any, record: Mapping[str, Any] | None) -> str | None:
    """``None`` for ordinary requests, ``block``/``severity`` for verified classifier calls, else ``unverified``."""
    if not isinstance(body, dict) or body.get("tools"):
        return None
    spec = ((record or {}).get("features") or {}).get("auto_mode") or {}
    trailing = [text(message.get("content")) for message in _trailing_user_messages(body.get("messages"))]
    envelope = "\n".join(reversed(trailing))
    contract = spec.get("request_contract") or {}
    opening_tag = contract.get("opening", "<transcript>")
    closing_tag = contract.get("closing", "</transcript>")
    opening, closing = envelope.find(opening_tag), envelope.rfind(closing_tag)
    if opening < 0 or closing <= opening:
        return None
    suffix = envelope[closing + len(closing_tag):]
    protocol = "severity" if "<severity>" in suffix else "block" if "<block>" in suffix else None
    prefix = spec.get("text")
    if not prefix or spec.get("match") != "system_prefix":
        return "unverified" if protocol else None
    system = body.get("system")
    pieces = [system] if isinstance(system, str) else [
        block.get("text", "") for block in system or []
        if isinstance(block, dict) and block.get("type") == "text"]
    if not any(isinstance(piece, str) and piece.startswith(prefix) for piece in pieces):
        return None
    if protocol is None:
        return "unverified"
    return protocol if spec.get("verified") is True else "unverified"


def _yolonot_value(raw: str) -> Any:
    match = _FENCE.fullmatch(raw)
    if match:
        raw = match.group(1)
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        stripped = re.sub(r"```(?:json)?\s*", "", raw).replace("```", "")
        decoder = json.JSONDecoder()
        index = 0
        while index < len(stripped):
            brace = stripped.find("{", index)
            if brace < 0:
                break
            try:
                candidate, _ = decoder.raw_decode(stripped, brace)
            except (ValueError, TypeError):
                index = brace + 1
                continue
            if isinstance(candidate, dict) and "decision" in candidate:
                return candidate
            index = brace + 1
    return None


def parse_block_evidence(raw: str, *, dialect: str = "native") -> tuple[str, str | None, str]:
    """Parse ``<block>`` verdict evidence as ``('unique'|'conflict'|'missing', verdict, cleaned)``."""
    relaxed = dialect == "safeguard"
    pat, flags = (_BLOCK_WS, re.I) if relaxed else (_BLOCK, 0)
    if len({v.lower() for v in pat.findall(raw)}) > 1:
        return "conflict", None, raw
    cleaned = re.sub(r"<thinking>[\s\S]*\Z", "", re.sub(r"<thinking>[\s\S]*?</thinking>", "", raw, flags=flags), flags=flags)
    visible = {v.lower() for v in pat.findall(cleaned)}
    return ("unique", next(iter(visible)), cleaned) if len(visible) == 1 else ("missing", None, cleaned)


def validate_reply(message: Any, protocol: str, *, is_error_envelope: Callable[[Any], bool]) -> str:
    """Return a bounded result code for one classifier reply (``valid`` and ``refusal`` are final)."""
    if not isinstance(message, dict):
        return "invalid_message"
    if is_error_envelope(message):
        return "error_envelope"
    if message.get("type") != "message" or not isinstance(message.get("content"), list):
        return "invalid_message"
    if message.get("stop_reason") == "refusal":
        return "refusal"
    raw = text(message.get("content"), separator="")
    if (protocol != "yolonot" and not raw
            and message.get("stop_reason") not in ("max_tokens", "model_context_window_exceeded")):
        return "refusal"
    if protocol == "yolonot":
        value = _yolonot_value(raw)
        if value is None:
            return "invalid_json"
        if not isinstance(value, dict) or value.get("decision") not in YOLONOT_DECISIONS:
            return "invalid_decision"
        if not all(isinstance(value.get(key), str) for key in ("short", "reasoning")):
            return "invalid_fields"
        if "risk" in value:
            if value["risk"] not in YOLONOT_RISKS:
                return "invalid_risk"
        elif not isinstance(value.get("compared_to"), str):
            return "invalid_comparison"
        return "valid"
    if protocol == "severity":
        cleaned = _THINKING.sub("", raw)
        if message.get("stop_reason") not in ("end_turn", "stop_sequence"):
            return "truncated"
        if "<thinking>" in cleaned:
            return "unclosed_thinking"
        values = _SEVERITY.findall(cleaned)
        if len(values) != 1 or not math.isfinite(float(values[0])):
            return "invalid_severity"
        return "valid"
    if protocol == "block":
        status, _, _ = parse_block_evidence(raw, dialect="native")
        return "valid" if status == "unique" else ("conflicting_block" if status == "conflict" else "missing_block")
    return "unverified_protocol"


def codex_guardian_openers(record: Mapping[str, Any] | None) -> dict[str, Any]:
    """Codex Guardian role openers from ``codex-features.json`` (fallback text when unverified)."""
    extracted = (record or {}).get("extracted") or {}
    features = extracted.get("features") or {}
    review = features.get("auto_review_policy") if isinstance(features.get("auto_review_policy"), dict) else {}
    guardian = features.get("guardian_v2_async") if isinstance(features.get("guardian_v2_async"), dict) else {}
    binary = extracted.get("binary") if isinstance(extracted.get("binary"), dict) else {}
    review_ok = review.get("verified") is True and isinstance(review.get("opener"), str) and review["opener"].strip()
    guardian_ok = (guardian.get("verified") is True and isinstance(guardian.get("opener"), str)
                   and guardian["opener"].strip())
    return {
        "auto_review_opener": review["opener"] if review_ok else CODEX_FALLBACK_OPENERS["auto_review_opener"],
        "guardian_v2_opener": guardian["opener"] if guardian_ok else CODEX_FALLBACK_OPENERS["guardian_v2_opener"],
        "guardian_v2_model": guardian.get("default_model") if guardian_ok else None,
        "verified": bool(review_ok),
        "guardian_v2_verified": bool(guardian_ok),
        "codex_version": binary.get("version"),
        "extracted_at": extracted.get("at"),
    }


def _inject_opener(value: str, opener: str) -> tuple[str, bool]:
    if value.lstrip().startswith(opener):
        return value, False
    cleaned = _CLAUDE_MONITOR_OPENER_RE.sub("", value, count=1)
    cleaned = _CLAUDE_CLI_OPENER_RE.sub("", cleaned, count=1).lstrip("\n")
    return (f"{opener}\n\n{cleaned}", True) if cleaned else (opener, True)


def adapt_for_codex(body: dict[str, Any], opener: str) -> tuple[dict[str, Any], bool]:
    """Candidate-local copy whose system prompt opens with the Codex Guardian reviewer role."""
    opener = opener.strip()
    if not opener:
        return body, False
    out = deepcopy(body)
    system = out.get("system")
    if isinstance(system, str):
        out["system"], changed = _inject_opener(system, opener)
        return out, changed
    if isinstance(system, list):
        blocks: list[Any] = []
        changed = injected = False
        for block in system:
            if (not injected and isinstance(block, dict) and block.get("type") == "text"
                    and isinstance(block.get("text"), str)):
                rewritten, changed = _inject_opener(block["text"], opener)
                blocks.append({**block, "text": rewritten})
                injected = True
            else:
                blocks.append(block)
        if not injected:
            blocks.insert(0, {"type": "text", "text": opener})
            changed = True
        out["system"] = blocks
        return out, changed
    out["system"] = opener
    return out, True


class AutoModeCounters:
    """Thread-safe counters for classifier recognition, verdicts and provider reviews."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: collections.Counter[tuple[str, str]] = collections.Counter()
        self._providers: collections.Counter[str] = collections.Counter()
        self._codex: collections.Counter[str] = collections.Counter()

    def note(self, protocol: str, result: str, candidate: str | None = None, message: Any = None) -> None:
        """Count one ``(protocol, result)``; log a digest (never text) for failed verdicts."""
        with self._lock:
            self._counts[(protocol, result)] += 1
        if candidate is not None and result not in ("valid", "refusal"):
            content = message.get("content") if isinstance(message, Mapping) else None
            digest = hashlib.sha256(text(content).encode()).hexdigest()[:12]
            _LOGGER.info("automode protocol=%s result=%s candidate=%s reply_sha=%s",
                         protocol, result, candidate, digest)

    def note_provider_review(self, event: str, count: int = 1) -> None:
        """Count one provider-side review event."""
        if event:
            with self._lock:
                self._providers[str(event)] += int(count)

    def note_codex(self, protocol: str) -> None:
        """Count one Codex Guardian framing adaptation."""
        with self._lock:
            self._codex["adapted"] += 1
            self._codex[f"protocol:{protocol}"] += 1

    def note_codex_error(self) -> None:
        """Count one isolated Codex Guardian framing error."""
        with self._lock:
            self._codex["errors"] += 1

    def status(self, route: str, record: Mapping[str, Any] | None, feature_error: str | None) -> dict[str, Any]:
        """The ``automode`` view (before provider details are merged in)."""
        spec = ((record or {}).get("features") or {}).get("auto_mode") or {}
        with self._lock:
            counts = {f"{protocol}:{result}": n for (protocol, result), n in self._counts.items()}
            providers = dict(self._providers)
        return {"version": VERSION, "route": route, "native_verified": spec.get("verified") is True,
                "feature_error": feature_error, "request_contract": spec.get("request_contract"),
                "verified_against": (record or {}).get("verified_against"), "counts": counts,
                "server_review_counts": providers}

    def codex_counts(self) -> dict[str, int]:
        """Codex Guardian adaptation counters."""
        with self._lock:
            return dict(self._codex)
