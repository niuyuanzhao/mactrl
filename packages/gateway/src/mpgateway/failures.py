"""Upstream failure contract: transport state and structured protocol fields drive routing.

Complete error objects are parsed before any diagnostic text is shortened. HTTP status,
structured error type/code, Google ``google.rpc`` details and local transport codes
decide the routing category independently of message wording. The canonical context
limit phrases (and a small set of provider phrases with no structured code) are the
only text compatibility fallbacks.

Categories (``UpstreamFailure.category``):

- ``too_long``: this candidate cannot hold the request; try the next one without cooldown.
- ``fatal``: request-level error (HTTP 400 / ``invalid_request_error``); stop routing.
- ``permission`` / ``refusal``: stop routing and return the upstream error.
- ``quota``: subscription quota exhausted; cool down until the upstream reset (capped).
- ``rate``: short rate/concurrency rejection; short fixed cooldown.
- ``hard``: 429/overloaded/missing model; exponential candidate backoff.
- ``soft``: network glitch, timeout or 5xx; short cooldown.
- ``none``: no cooldown.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any

CONTEXT_CODES = frozenset({"context_length_exceeded", "context_too_large"})
MISSING_MODEL_CODES = frozenset({"model_not_found"})
MISSING_MODEL_TYPES = frozenset({"not_found_error"})
PERMISSION_TYPES = frozenset({
    "authentication_error", "permission_error", "authorization_error", "PERMISSION_DENIED", "UNAUTHENTICATED",
})
PERMISSION_CODES = frozenset({
    "permission_denied", "access_denied", "unauthorized", "forbidden", "PERMISSION_DENIED", "UNAUTHENTICATED",
    401, 403,
})
REFUSAL_TYPES = frozenset({"refusal", "policy_refusal", "safety_refusal"})
REFUSAL_CODES = frozenset({"policy_refusal", "safety_refusal", "content_policy_violation"})
RATE_TYPES = frozenset({"rate_limit_error", "resource_exhausted", "RESOURCE_EXHAUSTED"})
QUOTA_CODES = frozenset({
    "usage_limit_reached", "subscription_sharing_usage_limit_exceeded",
    "enforced_spend_limit_reached", "insufficient_quota",
})
BILLING_TYPES = frozenset({"billing_error"})
CPA_COOLDOWN_CODE = "model_cooldown"
SERVICE_TYPES = frozenset({"api_error", "internal_server_error", "server_error", "overloaded_error", "timeout_error"})
LOCAL_SOFT = frozenset({
    "idle_timeout", "connect_timeout", "pool_timeout", "http_error", "request_failed",
    "stream_closed_before_terminal_event", "stream_closed_before_first_event", "aggregation_returned_none",
    "non_sse_invalid_json", "invalid_response_envelope", "response_failed", "empty_text_response",
})
LOCAL_RATE = frozenset({"queue_timeout"})
LOCAL_CODES = LOCAL_SOFT | LOCAL_RATE | {"classifier_candidate_timeout"}

_CONTEXT_COMPAT = re.compile(r"\A(?:prompt is too long|input is too long for requested model)\b", re.I)
_CREDIT_COMPAT = re.compile(
    r"\A(?:Your credit balance is too low to access the Anthropic API"
    r"|You have reached your specified (?:workspace )?API usage limits)\b"
)
_VIRTUAL_KEY_INACTIVE_COMPAT = re.compile(
    r"\Avirtual key (?:is (?:inactive|no longer active)|has expired|not found or inactive)\b", re.I,
)
# AI Studio relay message for models that need a paid key or subscription on every account.
_AISTUDIO_PLAN_REQUIRED = re.compile(
    "\\A\u6a21\u578b\\s+\\S+\\s+\u9700\u8981\\s+\u4ed8\u8d39\\s*API\\s*key\\s*\u6216\\s*Google\\s+AI\\s+"
    "(?:Ultra|Pro)\\s+\u8ba2\u9605\uff0c\u542f\u7528\u7684\u8d26\u6237\u90fd\u4e0d\u5177\u5907\\Z"
)
_GOOGLE_TOS_DISABLED = re.compile(
    r"(?:This service has been disabled in this account for violation of Terms of Service"
    r"|service has been disabled in this account.*Terms of Service)",
    re.I,
)
_TOS_ERRORINFO_REASONS = frozenset({"TOS_VIOLATION", "ACCOUNT_DISABLED", "SERVICE_DISABLED"})
_NUMBERS = re.compile(r"(\d+)\s*tokens?\s*>\s*(\d+)", re.I)
_GOOGLE_CONTEXT = re.compile(
    r"\AThe input token count exceeds the maximum number of tokens allowed\s*\(?(\d+)\)?"
    r"(?:;\s*input token count:\s*(\d+))?\.?\Z"
)
_HTTP_LOCAL = re.compile(r"\Ahttp_(\d{3})(?:\b|_)")
_DURATION = re.compile(r"\A(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?\Z")
_AISTUDIO_USAGE_LIMIT = re.compile(
    r"You've reached your usage limit for this model"
    r"(?:\s*\(resets in (?:(\d+)\s*hours?(?:,\s*(\d+)\s*minutes?)?|(\d+)\s*minutes?)\))?",
    re.I,
)
_AISTUDIO_QUOTA_EXCEEDED = re.compile(
    r"You exceeded your current quota, please check your plan and billing details\b"
    r"(?:.*?\bPlease retry in ((?:\d+h)?(?:\d+m)?(?:\d+(?:\.\d+)?s)))?",
    re.I | re.S,
)
_MESSAGE_LIMIT = 4000
_CONTENT_BLOCK_TYPES = frozenset({
    "text", "thinking", "redacted_thinking", "tool_use", "server_tool_use", "web_search_tool_result",
    "web_fetch_tool_result", "mcp_tool_use", "mcp_tool_result", "fallback", "text_delta", "thinking_delta",
    "signature_delta", "input_json_delta", "citations_delta",
})


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return max(0.0, float(value))


def _duration_seconds(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    match = _DURATION.fullmatch(value.strip())
    if not match or not any(match.groups()):
        return None
    hours, minutes, seconds = match.groups()
    total = int(hours or 0) * 3600 + int(minutes or 0) * 60 + float(seconds or 0)
    return max(0.0, total) if math.isfinite(total) else None


def _google_details(error: Any) -> tuple[str | None, float | None]:
    details = error.get("details") if isinstance(error, dict) else None
    if not isinstance(details, list):
        return None, None
    reason, delay = None, None
    for item in details:
        if not isinstance(item, dict):
            continue
        dtype = str(item.get("@type") or "")
        if dtype.endswith("/google.rpc.ErrorInfo") and isinstance(item.get("reason"), str):
            reason = item["reason"]
            meta = item.get("metadata")
            if delay is None and isinstance(meta, dict):
                delay = _duration_seconds(meta.get("quotaResetDelay"))
        elif dtype.endswith("/google.rpc.RetryInfo") and delay is None:
            delay = _duration_seconds(item.get("retryDelay"))
    return reason, delay


def _aistudio_resource(
    status: int, explicit: bool, compat: bool, kind: Any, message: Any,
) -> tuple[str | None, float | None]:
    if status not in (0, 200, 429) or explicit or compat or not isinstance(message, str):
        return None, None
    if kind not in (None, "rate_limit_error", "resource_exhausted", "RESOURCE_EXHAUSTED", "api_error"):
        return None, None
    lowered = message.lower()
    if "per minute per user" in lowered:
        return "rate", None
    plan = _AISTUDIO_USAGE_LIMIT.search(message)
    if plan:
        hours, minutes, only_minutes = plan.groups()
        delay: float | None = None
        if hours is not None or minutes is not None:
            delay = int(hours or 0) * 3600 + int(minutes or 0) * 60
        elif only_minutes is not None:
            delay = int(only_minutes) * 60
        if delay is not None and delay < 300.0:
            return "rate", delay
        return "quota", delay
    quota = _AISTUDIO_QUOTA_EXCEEDED.search(message)
    if quota:
        delay = _duration_seconds(quota.group(1))
        if "per day limit exceeded" in lowered or delay is None or delay >= 300.0:
            return "quota", delay
        return "rate", delay
    return None, None


def _header(headers: Mapping[str, str] | None, name: str) -> str | None:
    if not headers:
        return None
    for key, value in headers.items():
        if str(key).lower() == name:
            return str(value)
    return None


def _retry_after(headers: Mapping[str, str] | None, error: Mapping[str, Any], detail_delay: float | None = None,
                 *, now: float | None = None) -> float | None:
    current = time.time() if now is None else now
    seconds = _number(error.get("resets_in_seconds"))
    if seconds is None:
        seconds = detail_delay
    at = _number(error.get("resets_at"))
    if seconds is not None:
        return current + seconds
    if at is not None:
        return at
    value = _header(headers, "retry-after")
    if value is None:
        return None
    try:
        parsed = float(value)
        return current + max(0.0, parsed) if math.isfinite(parsed) else None
    except (ValueError, TypeError):
        try:
            result = parsedate_to_datetime(value)
        except (ValueError, TypeError, OverflowError):
            return None
        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)
        return result.timestamp()


@dataclass(frozen=True)
class UpstreamFailure:
    """Typed upstream or local failure with legacy routing categories."""

    http_status: int = 0
    error_type: str | None = None
    error_code: str | int | None = None
    message: str = ""
    phase: str = "headers"
    streamed_content: bool = False
    retry_at: float | None = None
    local_code: str | None = None
    context_tokens: int | None = None
    context_limit: int | None = None
    context_compat: bool = False
    quota_compat: bool = False
    virtual_key_inactive: bool = False
    account_disabled: bool = False
    google_resource: str | None = None
    cpa_model_cooldown: bool = False
    request_id: str | None = None
    category_override: str | None = None
    payload: dict | None = field(default=None, repr=False, compare=False)
    answer: dict | None = field(default=None, repr=False, compare=False)

    @property
    def category(self) -> str:
        if self.category_override is not None:
            return self.category_override
        if self.virtual_key_inactive or self.account_disabled:
            return "quota"
        if self.error_type in PERMISSION_TYPES or self.error_code in PERMISSION_CODES or self.http_status in (401, 403):
            return "permission"
        if self.error_type in REFUSAL_TYPES or self.error_code in REFUSAL_CODES:
            return "refusal"
        if self.error_code in CONTEXT_CODES or self.error_type in CONTEXT_CODES or self.context_compat:
            return "too_long"
        if (self.error_type in QUOTA_CODES or self.error_code in QUOTA_CODES or self.error_type in BILLING_TYPES
                or self.http_status == 402 or self.quota_compat):
            return "quota"
        if self.google_resource in ("quota", "rate"):
            return self.google_resource
        if self.cpa_model_cooldown:
            return "quota"
        if self.local_code in LOCAL_RATE:
            return "rate"
        if self.http_status == 429 or self.error_type in RATE_TYPES:
            return "hard"
        if self.http_status >= 500:
            return "soft"
        if self.error_code in MISSING_MODEL_CODES or self.error_type in MISSING_MODEL_TYPES or self.http_status == 404:
            return "hard"
        if self.http_status == 400 or self.error_type == "invalid_request_error":
            return "fatal"
        if self.error_type == "overloaded_error":
            return "hard"
        if self.error_type in SERVICE_TYPES or self.local_code in LOCAL_SOFT:
            return "soft"
        return "none"

    @property
    def retryable(self) -> bool:
        return not self.streamed_content and (
            self.category == "soft" or self.local_code == "classifier_candidate_timeout"
        )

    @property
    def cools_down(self) -> bool:
        return self.category in ("quota", "rate", "hard", "soft")

    @property
    def google_unexplained_exhausted(self) -> bool:
        """A Google 429 RESOURCE_EXHAUSTED carrying no ErrorInfo reason and no reset time."""
        if self.google_resource != "rate" or self.retry_at is not None:
            return False
        error = self.payload.get("error") if isinstance(self.payload, dict) else None
        if not isinstance(error, dict):
            return False
        reason, delay = _google_details(error)
        return reason is None and delay is None

    @property
    def classifier_fallback(self) -> bool:
        return (self.category == "fatal" and self.http_status == 400 and self.error_type == "invalid_request_error"
                and self.error_code in (None, "invalid_request_error"))

    @property
    def safe_message(self) -> str:
        return self.message or self.local_code or "Upstream request failed"

    def public(self) -> dict[str, Any]:
        """Return the client-facing error envelope (the parsed upstream error when present)."""
        if self.payload is not None:
            return copy.deepcopy(self.payload)
        error: dict[str, Any] = {"type": self.error_type or "api_error", "message": self.safe_message}
        if self.error_code is not None:
            error["code"] = self.error_code
        payload: dict[str, Any] = {"type": "error", "error": error}
        if self.request_id:
            payload["request_id"] = self.request_id
        return payload

    def metadata(self) -> dict[str, Any]:
        """Return log metadata without message text, request IDs, credentials or payload."""
        return {
            "http_status": self.http_status, "error_type": self.error_type, "error_code": self.error_code,
            "phase": self.phase, "streamed_content": self.streamed_content, "local_code": self.local_code,
            "category": self.category,
            "message_sha": hashlib.sha256(self.message.encode("utf-8", "replace")).hexdigest()[:12],
        }

    def at(self, phase: str, *, streamed_content: bool | None = None, status: int | None = None) -> UpstreamFailure:
        """Return a copy relocated to another phase, keeping an upstream error status over a local one."""
        keep = status is None or (self.http_status >= 400 and status < 400)
        return replace(
            self, phase=phase,
            streamed_content=self.streamed_content if streamed_content is None else streamed_content,
            http_status=self.http_status if keep else status,
        )

    def __str__(self) -> str:
        return json.dumps(self.public(), ensure_ascii=False)


def local(code: str, *, phase: str = "transport", status: int = 0, streamed_content: bool = False,
          message: str = "") -> UpstreamFailure:
    """Build a failure raised by the gateway itself (timeouts, envelope errors, preflight)."""
    return UpstreamFailure(http_status=status, local_code=code, phase=phase, streamed_content=streamed_content,
                           message=message[:_MESSAGE_LIMIT])


def _parse_json_dict(text: Any) -> dict | None:
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped.startswith("{"):
        return None
    try:
        parsed = json.loads(stripped)
    except (ValueError, TypeError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _unwrap_error(error: Any, *, max_depth: int = 3) -> Any:
    current = error
    outer_permission = False
    for _ in range(max_depth):
        if isinstance(current, str):
            parsed = _parse_json_dict(current)
            if parsed is None:
                break
            inner = parsed.get("error")
            current = inner if isinstance(inner, (dict, str)) else parsed
            continue
        if not isinstance(current, dict):
            break
        cur_type, cur_code = current.get("type"), current.get("code")
        if cur_type in REFUSAL_TYPES or _hashable(cur_code) in REFUSAL_CODES:
            break
        if cur_type in PERMISSION_TYPES or _hashable(cur_code) in PERMISSION_CODES:
            outer_permission = True
        inner = current.get("error")
        if isinstance(inner, (dict, str)):
            current = inner
            continue
        msg = current.get("message")
        if isinstance(msg, str) and not current.get("details") and cur_code is None:
            parsed = _parse_json_dict(msg)
            if parsed is not None:
                msg_inner = parsed.get("error")
                if isinstance(msg_inner, (dict, str)):
                    current = msg_inner
                    continue
                if any(k in parsed for k in ("code", "status", "details")) and isinstance(parsed.get("message"), str):
                    current = parsed
                    continue
        break
    if isinstance(current, str) and current.strip():
        current = {"message": current}
    if isinstance(current, dict) and outer_permission:
        if (current.get("type") not in PERMISSION_TYPES and current.get("status") not in PERMISSION_TYPES
                and _hashable(current.get("code")) not in PERMISSION_CODES):
            current = {**current, "type": "permission_error"}
    return current


def _hashable(value: Any) -> Any:
    return value if isinstance(value, (str, int)) and not isinstance(value, bool) else None


def as_bridge_failure(failure: UpstreamFailure, cooldown_s: float, *, now: float | None = None) -> UpstreamFailure:
    """Read a web-session bridge's mapped failure as a short told rate cooldown instead of the hard ladder.

    A bridge reports one stalled or canned-reply turn (502/504, streamed as ``overloaded_error``) and its
    own account cooldown (429 with Retry-After) in provider error shapes. Neither means the model is gone:
    the candidate waits the told Retry-After, else the bridge's own cooldown ``cooldown_s``, and is not
    retried at once. Local transport failures and every other category pass through unchanged.
    """
    if failure.local_code is not None or failure.category not in ("hard", "soft"):
        return failure
    if not (failure.http_status == 429 or failure.http_status >= 500
            or failure.error_type in RATE_TYPES or failure.error_type in SERVICE_TYPES):
        return failure
    current = time.time() if now is None else now
    retry_at = failure.retry_at if failure.retry_at is not None else current + max(1.0, cooldown_s)
    return replace(failure, category_override="rate", retry_at=retry_at)


def _sse_error_payload(raw_text: str) -> dict | None:
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        parsed = _parse_json_dict(stripped[5:])
        if parsed is not None and (
            parsed.get("error") is not None or parsed.get("type") in ("error", "response.failed")
            or parsed.get("status") == "failed"
        ):
            return parsed
    return None


def _positive_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def from_payload(payload: Any, *, status: int = 0, headers: Mapping[str, str] | None = None,
                 phase: str = "headers", streamed_content: bool = False, force: bool = False,
                 now: float | None = None) -> UpstreamFailure | None:
    """Recognise top-level errors and nested Responses terminal failures in a decoded payload."""
    if not isinstance(payload, dict):
        return local("invalid_response_envelope", status=status, phase=phase,
                     streamed_content=streamed_content) if force else None
    nested = payload.get("response")
    obj = nested if isinstance(nested, dict) else payload
    failure_event = payload.get("type") == "response.failed" or obj.get("status") == "failed"
    marked = failure_event or obj.get("error") is not None or obj.get("type") == "error"
    if not marked and not force:
        return None
    error = _unwrap_error(obj.get("error"), max_depth=3)
    if not isinstance(error, dict):
        error = obj if force and any(k in obj for k in ("code", "message")) else {}
    message = error.get("message")
    message = message if isinstance(message, str) else ""
    status_name = error.get("status") if isinstance(error.get("status"), str) else None
    kind = error.get("type")
    kind = kind if isinstance(kind, str) else status_name
    if status_name in ("PERMISSION_DENIED", "UNAUTHENTICATED") and kind in (None, "api_error"):
        kind = status_name
    code = _hashable(error.get("code"))
    if code is None and isinstance(error.get("details"), dict):
        code = _hashable(error["details"].get("error_code"))
    explicit = kind in PERMISSION_TYPES | REFUSAL_TYPES or code in PERMISSION_CODES | REFUSAL_CODES
    compat = (status in (0, 200, 400) and not explicit and code is None and kind in (None, "invalid_request_error")
              and _CONTEXT_COMPAT.search(message) is not None)
    google_context = (_GOOGLE_CONTEXT.fullmatch(message) if status in (0, 200, 400) and not explicit
                      and code == 400 and error.get("status") == "INVALID_ARGUMENT" else None)
    compat = compat or google_context is not None
    credit_compat = (status in (0, 200, 400) and not explicit and not compat and code is None
                     and kind in (None, "invalid_request_error") and _CREDIT_COMPAT.search(message) is not None)
    virtual_key_inactive = (
        status in (0, 200, 403) and code in (None, 403)
        and kind in (None, "permission_error", "authentication_error", "api_error", "PERMISSION_DENIED")
        and (_VIRTUAL_KEY_INACTIVE_COMPAT.search(message) is not None
             or _AISTUDIO_PLAN_REQUIRED.search(message) is not None)
    )
    context = code in CONTEXT_CODES or kind in CONTEXT_CODES or compat
    numbers = _NUMBERS.search(message) if context else None
    detail_reason, detail_delay = _google_details(error)
    account_disabled = status in (0, 200, 403) and (
        detail_reason in _TOS_ERRORINFO_REASONS or _GOOGLE_TOS_DISABLED.search(message) is not None
    )
    aistudio_res, aistudio_delay = _aistudio_resource(status, explicit, compat, kind, message)
    if detail_delay is None and aistudio_delay is not None:
        detail_delay = aistudio_delay
    current = time.time() if now is None else now
    cpa_reset = (_number(error.get("reset_seconds"))
                 if status in (0, 200, 429) and not explicit and not context and code == CPA_COOLDOWN_CODE else None)
    retry_at = current + cpa_reset if cpa_reset is not None else _retry_after(headers, error, detail_delay, now=current)
    google_resource = aistudio_res
    if (status in (0, 200, 429) and not explicit and not context and code == 429
            and error.get("status") == "RESOURCE_EXHAUSTED"):
        if detail_reason == "QUOTA_EXHAUSTED":
            google_resource = "quota" if retry_at is not None else "hard"
        elif detail_reason in (None, "RATE_LIMIT_EXCEEDED"):
            google_resource = "rate"
    if numbers:
        context_tokens, context_limit = int(numbers[1]), int(numbers[2])
    elif google_context:
        context_tokens = int(google_context[2]) if google_context[2] else None
        context_limit = int(google_context[1])
    else:
        context_tokens = _positive_int(error.get("context_tokens")) if context else None
        context_limit = _positive_int(error.get("context_limit")) if context else None
    request_id = payload.get("request_id") or obj.get("request_id")
    request_id = request_id if isinstance(request_id, str) else None
    envelope = None
    if error:
        envelope = {"type": "error", "error": copy.deepcopy(error)}
        if request_id:
            envelope["request_id"] = request_id
    return UpstreamFailure(
        http_status=status, error_type=kind, error_code=code, message=message[:_MESSAGE_LIMIT], phase=phase,
        streamed_content=streamed_content, retry_at=retry_at,
        local_code="response_failed" if failure_event and not error else None,
        context_tokens=context_tokens, context_limit=context_limit, context_compat=compat,
        quota_compat=credit_compat, virtual_key_inactive=virtual_key_inactive, account_disabled=account_disabled,
        google_resource=google_resource, cpa_model_cooldown=cpa_reset is not None, request_id=request_id,
        payload=envelope,
    )


def from_http(status: int, content: bytes | str, headers: Mapping[str, str] | None = None, *,
              phase: str = "headers", now: float | None = None) -> UpstreamFailure | None:
    """Classify a complete HTTP response body; ``None`` means a healthy non-error 2xx body."""
    try:
        payload = json.loads(content)
    except (ValueError, TypeError, UnicodeDecodeError, RecursionError):
        if status < 400:
            return local("non_sse_invalid_json", status=status, phase=phase)
        raw_text = content.decode("utf-8", "replace") if isinstance(content, bytes) else str(content)
        sse_payload = _sse_error_payload(raw_text)
        if sse_payload is not None:
            return from_payload(sse_payload, status=status, headers=headers, phase=phase, force=True, now=now)
        msg = raw_text[:_MESSAGE_LIMIT]
        return UpstreamFailure(
            http_status=status, phase=phase, message=msg,
            virtual_key_inactive=status == 403 and (
                _VIRTUAL_KEY_INACTIVE_COMPAT.search(msg) is not None
                or _AISTUDIO_PLAN_REQUIRED.search(msg) is not None),
            account_disabled=status == 403 and _GOOGLE_TOS_DISABLED.search(msg) is not None,
            retry_at=_retry_after(headers, {}, now=now),
        )
    if status >= 400:
        return from_payload(payload, status=status, headers=headers, phase=phase, force=True, now=now)
    if not isinstance(payload, dict):
        return local("invalid_response_envelope", status=status, phase=phase)
    return from_payload(payload, status=status, headers=headers, phase=phase, now=now)


def classify_http_failure(status: int, headers: Mapping[str, str] | None,
                          body: bytes | str | Mapping[str, Any] | None) -> UpstreamFailure:
    """Classify a non-2xx response or an in-band error object, never returning ``None``."""
    if isinstance(body, Mapping):
        failure = from_payload(dict(body), status=status, headers=headers, force=True)
    else:
        failure = from_http(status, body if body is not None else b"", headers)
    return failure if failure is not None else local("http_error", status=status, phase="headers")


def event_has_content(name: str | None, data: str) -> bool:
    """Return whether one SSE event carries model content (text, thinking, tools or choices)."""
    try:
        obj = json.loads(data)
    except (ValueError, TypeError, RecursionError):
        return False
    if not isinstance(obj, dict):
        return False
    kind = obj.get("type") or name
    if kind in ("content_block_start", "content_block_delta"):
        block = obj.get("content_block") or obj.get("delta") or {}
        return isinstance(block, dict) and block.get("type") in _CONTENT_BLOCK_TYPES
    if kind in ("response.output_text.delta", "response.output_item.added"):
        return True
    return bool(obj.get("choices"))


def classify_transport_error(exc: BaseException, *, phase: str = "transport", streamed_content: bool = False
                             ) -> UpstreamFailure:
    """Map a transport exception to a local soft failure code (idle/connect/pool timeout or HTTP error)."""
    import httpx

    for cls, code in ((httpx.ReadTimeout, "idle_timeout"), (httpx.ConnectTimeout, "connect_timeout"),
                      (httpx.PoolTimeout, "pool_timeout")):
        if isinstance(exc, cls):
            return local(code, phase=phase, streamed_content=streamed_content)
    if isinstance(exc, TimeoutError):
        return local("idle_timeout", phase=phase, streamed_content=streamed_content)
    code = "http_error" if isinstance(exc, (httpx.HTTPError, OSError)) else "request_failed"
    return local(code, phase=phase, streamed_content=streamed_content, message=type(exc).__name__)


def from_event(payload: Any, *, status: int = 0, headers: Mapping[str, str] | None = None,
               force: bool = False) -> UpstreamFailure | None:
    """Classify an in-stream SSE error event payload."""
    return from_payload(payload, status=status, headers=headers, phase="stream", force=force)


def coerce(value: Any, *, status: int = 0, phase: str = "transport", streamed_content: bool = False
           ) -> UpstreamFailure:
    """Normalize a failure, error mapping or local reason code into an ``UpstreamFailure``."""
    if isinstance(value, UpstreamFailure):
        return value.at(value.phase, streamed_content=streamed_content or value.streamed_content,
                        status=status or value.http_status)
    if isinstance(value, dict):
        failure = from_payload(value, status=status, phase=phase, streamed_content=streamed_content, force=True)
        assert failure is not None
        return failure
    raw = str(value or "")
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        match = _HTTP_LOCAL.match(raw)
        actual_status = status or (int(match[1]) if match else 0)
        code = raw.split(":", 1)[0]
        return UpstreamFailure(http_status=actual_status, message=raw[:_MESSAGE_LIMIT], phase=phase,
                               streamed_content=streamed_content, local_code=code if code in LOCAL_CODES else None)
    failure = from_payload(payload, status=status, phase=phase, streamed_content=streamed_content, force=True)
    assert failure is not None
    return failure
