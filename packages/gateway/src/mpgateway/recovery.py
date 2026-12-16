"""Split a compaction request that does not fit, then reattach the newest part.

Only requests marked as compaction are split; the final user message before any
system/developer trailers is the client's compaction directive. The upstream's
``N tokens > M maximum`` locates the cut: the
longest prefix that fits (on a tool-exchange-safe user boundary) is summarized first,
and the suffix is appended verbatim after that summary and sent with the same
directive. The client keeps owning the compaction boundary and the final answer.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .failures import UpstreamFailure
from .shaping import tool_groups

FIT_MARGIN = 0.85


@dataclass
class AttemptResult:
    """One compaction call: the aggregated answer, or the failure that ended it."""

    message: dict[str, Any] | None = None
    failure: UpstreamFailure | None = None

    @property
    def ok(self) -> bool:
        return self.failure is None and self.message is not None


Execute = Callable[[dict[str, Any]], Awaitable[AttemptResult]]


def _compaction_directive_index(messages: list[Any]) -> int | None:
    """Locate a final user directive before notices, with at least two history messages."""
    for index in range(len(messages) - 1, 1, -1):
        message = messages[index]
        role = message.get("role") if isinstance(message, Mapping) else None
        if isinstance(role, str) and role in ("system", "developer"):
            continue
        return index if role == "user" else None
    return None


def safe_cuts(history: list[Any]) -> list[int]:
    """Cut positions outside every tool exchange where the suffix starts with a user message."""
    spans: dict[int, tuple[int, int]] = {}
    for index, group in tool_groups(history).items():
        first, _ = spans.get(group, (index, index))
        spans[group] = (first, index)
    changes = [0] * (len(history) + 1)
    for first, last in spans.values():
        changes[first + 1] += 1
        changes[last + 1] -= 1
    cuts: list[int] = []
    crossing = 0
    for index in range(1, len(history)):
        crossing += changes[index]
        if crossing == 0 and isinstance(history[index], Mapping) and history[index].get("role") == "user":
            cuts.append(index)
    return cuts


def locate(history: list[Any], cuts: list[int], failure: UpstreamFailure) -> tuple[int, str]:
    """The longest fitting prefix by the upstream's token numbers, else the byte midpoint."""
    weights = [0]
    for message in history:
        weights.append(weights[-1] + len(json.dumps(message, ensure_ascii=False).encode()))
    tokens, limit = failure.context_tokens, failure.context_limit
    if tokens and limit and limit < tokens:
        target = weights[-1] * limit / tokens * FIT_MARGIN
        fitting = [c for c in cuts if weights[c] <= target]
        return (max(fitting) if fitting else min(cuts)), "located"
    return min(cuts, key=lambda i: abs(weights[i] - weights[-1] / 2)), "halved"


def _summary_message(result: AttemptResult) -> dict[str, Any] | None:
    message = result.message
    if (not isinstance(message, Mapping) or message.get("stop_reason") not in ("end_turn", "stop_sequence")
            or any(isinstance(b, Mapping) and b.get("type") == "tool_use" for b in message.get("content") or [])):
        return None
    text = "".join(str(b.get("text") or "") for b in message.get("content") or []
                   if isinstance(b, Mapping) and b.get("type") == "text")
    return {"role": "user", "content": [{"type": "text", "text": text}]} if text.strip() else None


class CompactionRecovery:
    """Bounded split-and-reattach of one compaction request (summaries cached per prefix)."""

    def __init__(self, max_calls: int = 8, *, split_on_rate: bool = False) -> None:
        self.remaining = max_calls
        self.summaries: dict[str, dict[str, Any]] = {}
        self.split_on_rate = split_on_rate
        self._rate_splits = 0
        self._rate_proven_healthy = False
        self.events: list[dict[str, Any]] = []

    async def run(self, body: Mapping[str, Any], initial: AttemptResult, execute: Execute) -> AttemptResult:
        """Recover a failed compaction call; returns the final result (the initial one when unsplittable)."""
        messages = body.get("messages")
        if not isinstance(messages, list) or (directive_idx := _compaction_directive_index(messages)) is None:
            return initial
        self._rate_splits = 0
        self._rate_proven_healthy = False
        return await self._compact(body, messages[:directive_idx], messages[directive_idx:], initial, execute)

    def _can_split(self, failure: UpstreamFailure | None, history: list[Any]) -> bool:
        if failure is None:
            return False
        if failure.category == "too_long":
            return True
        if not self.split_on_rate or failure.category != "rate" or failure.local_code == "queue_timeout":
            return False
        if self._rate_splits == 0:
            return True
        if self._rate_splits >= 2:
            return False
        if self._rate_proven_healthy:
            return True
        return sum(len(json.dumps(m, ensure_ascii=False).encode()) for m in history) >= 8_000_000

    async def _call(self, body: Mapping[str, Any], history: list[Any], directive_tail: list[Any],
                    execute: Execute) -> AttemptResult | None:
        if self.remaining <= 0:
            return None
        self.remaining -= 1
        return await execute({**body, "stream": False, "messages": [*history, *directive_tail]})

    async def _compact(self, body: Mapping[str, Any], history: list[Any], directive_tail: list[Any],
                       result: AttemptResult, execute: Execute) -> AttemptResult:
        failure = result.failure
        if not self._can_split(failure, history) or self.remaining < 2 or len(history) < 2:
            return result
        cuts = safe_cuts(history)
        if not cuts:
            self.events.append({"kind": "unsplittable", "messages": len(history)})
            return result
        assert failure is not None
        if failure.category == "rate":
            self._rate_splits += 1
        cut, basis = locate(history, cuts, failure)
        prefix, suffix = history[:cut], history[cut:]
        key = hashlib.sha256(json.dumps([body.get("system"), prefix, directive_tail], sort_keys=True,
                                        ensure_ascii=False).encode()).hexdigest()
        summary = self.summaries.get(key)
        if summary is None:
            self.events.append({"kind": "split", "basis": basis, "prefix": len(prefix), "suffix": len(suffix)})
            compacted = await self._call(body, prefix, directive_tail, execute)
            if compacted is None:
                return result
            if not compacted.ok:
                compacted = await self._compact(body, prefix, directive_tail, compacted, execute)
            if not compacted.ok:
                return compacted
            if isinstance(compacted.message, Mapping) and compacted.message.get("stop_reason") == "refusal":
                return compacted
            summary = _summary_message(compacted)
            if summary is None:
                return result
            self._rate_proven_healthy = True
            self.summaries[key] = summary
        self.events.append({"kind": "reattach", "basis": basis, "summarized": len(prefix), "preserved": len(suffix)})
        continued = await self._call(body, [summary, *suffix], directive_tail, execute)
        if continued is None:
            return result
        if not continued.ok and self._can_split(continued.failure, [summary, *suffix]):
            continued = await self._compact(body, [summary, *suffix], directive_tail, continued, execute)
        if continued.ok:
            self.events.append({"kind": "complete", "calls_remaining": self.remaining})
        return continued
