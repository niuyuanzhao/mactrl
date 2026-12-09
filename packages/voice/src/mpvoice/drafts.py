"""Single-use confirmation reducer for staged voice actions."""

from __future__ import annotations

import json
import math
import threading
import time
from collections.abc import Callable
from typing import Any, Literal, TypeVar
from uuid import uuid4

from mpcore.evidence import EvidenceStore
from mpcore.watch import WatchHub as BoundedEventBus, WatchSubscription

_MAX_UINT = 2**53 - 1
_TRIM = "\t\n\v\f\r \xa0                　﻿"


def _nonblank(value: str) -> str:
    if not value.strip(_TRIM):
        raise ValueError("Expected a nonblank string.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Expected valid Unicode text.") from None
    return value


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate voice draft field.")
    return obj


_Kind = Literal["message", "tier1_approval", "answer"]
_PARTITION = "voice-drafts"
_T = TypeVar("_T")


class VoiceHub:
    """Keep a bounded readback projection; EvidenceStore owns dispatch authority.

    Use the hub on the subscribing event loop when watchers are attached. The
    dispatcher runs outside the reducer lock, after permanent consumption.
    """

    def __init__(self, evidence_store: EvidenceStore, *, bus_capacity: int = 128) -> None:
        if type(bus_capacity) is not int or bus_capacity < 1:
            raise ValueError("Bus capacity must be a positive integer.")
        self._evidence = evidence_store
        self._capacity = bus_capacity
        self._drafts: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()
        self._bus = BoundedEventBus(replay_capacity=bus_capacity, queue_capacity=bus_capacity,
                                    on_overflow="resync", snapshot_fn=self.snapshot)

    def stage_draft(
        self, kind: _Kind, target_ref: str, summary: str, payload: Any, *, ttl_seconds: float = 60.0,
    ) -> tuple[str, dict[str, Any]]:
        """Record a frozen intent without evicting a pending draft, then publish its readback."""
        if type(kind) is not str or kind not in ("message", "tier1_approval", "answer"):
            raise ValueError("Unsupported draft kind.")
        for text, limit in ((target_ref, 1024), (summary, 4096)):
            if type(text) is not str or len(text) > limit:
                raise ValueError("Invalid draft text.")
            _nonblank(text)
        if (type(ttl_seconds) not in (int, float) or not 0 < ttl_seconds <= _MAX_UINT / 1000
                or not math.isfinite(ttl_seconds)):
            raise ValueError("Invalid draft lifetime.")
        try:
            encoded = json.dumps(payload, allow_nan=False, ensure_ascii=False)
            if len(encoded.encode("utf-8")) > 65_536:
                raise ValueError("Draft payload exceeds the size limit.")
            json.loads(encoded, object_pairs_hook=_unique_object)
        except (ValueError, TypeError, RecursionError):
            raise ValueError("Expected a valid JSON draft payload of at most 64 KiB.") from None

        draft_id = uuid4().hex
        with self._lock:
            pending = {item["draft_id"]: item for item in self._pending()}
            if len(pending) >= self._capacity:
                raise RuntimeError("Voice draft capacity exhausted.")
            expires_at_ms = int(time.time() * 1000 + ttl_seconds * 1000)
            if not 0 <= expires_at_ms <= _MAX_UINT:
                raise ValueError("Draft expiry exceeds the wire range.")
            readback = {"type": "draft.staged", "draft_id": draft_id, "summary": summary, "expires_at_ms": expires_at_ms}
            if not self._evidence.record(
                _PARTITION, draft_id, (kind, target_ref, encoded), ttl_seconds=ttl_seconds, evict_active=False,
            ):
                raise RuntimeError("Voice draft capacity exhausted.")
            pending[draft_id] = readback
            self._drafts = pending
            self._bus.publish("draft.staged", readback)
        return draft_id, readback.copy()

    def claim_draft(
        self, draft_id: str, *, fresh_target_ref: str,
    ) -> tuple[_Kind, str, Any]:
        """Atomically consume the draft and publish watch events on the calling event-loop thread."""
        with self._lock:
            witness = self._consume(draft_id)
            if witness is None:
                raise PermissionError("Draft is unavailable for confirmation.")
            kind, target_ref, encoded = witness
            if type(fresh_target_ref) is not str or target_ref != fresh_target_ref:
                self._bus.publish("draft.rejected", {"draft_id": draft_id, "reason": "target_mismatch"})
                raise PermissionError("Draft target no longer matches.")
            self._bus.publish("draft.consumed", {"draft_id": draft_id})
        return kind, target_ref, json.loads(encoded)

    def confirm_draft(
        self, draft_id: str, *, fresh_target_ref: str, dispatcher: Callable[[_Kind, str, Any], _T],
    ) -> _T:
        """Consume the intent before checking the fresh target or dispatching it."""
        kind, target_ref, payload = self.claim_draft(draft_id, fresh_target_ref=fresh_target_ref)
        return dispatcher(kind, target_ref, payload)

    def cancel_draft(self, draft_id: str) -> bool:
        """Consume a draft without executing its intent."""
        with self._lock:
            if self._consume(draft_id) is None:
                return False
            self._bus.publish("draft.canceled", {"draft_id": draft_id})
            return True

    def snapshot(self) -> dict[str, Any]:
        """Return currently claimable draft readbacks without action payloads."""
        with self._lock:
            return {"drafts": [draft.copy() for draft in self._pending()]}

    def subscribe(self, *, after_seq: int | None = None) -> WatchSubscription:
        """Subscribe with bounded replay and an explicit snapshot after overflow."""
        with self._lock:
            return self._bus.subscribe(after_seq=after_seq)

    def _pending(self) -> list[dict[str, Any]]:
        return [readback for draft_id, readback in self._drafts.items()
                if self._evidence.match(_PARTITION, draft_id, None, matcher=_any_witness).status == "verified"]

    def _consume(self, draft_id: str) -> tuple[_Kind, str, str] | None:
        if type(draft_id) is not str or self._drafts.pop(draft_id, None) is None:
            return None
        claimed = self._evidence.claim(_PARTITION, draft_id, None, matcher=_any_witness)
        return claimed.witness if claimed.status == "claimed" else None


def _any_witness(_witness: Any, _expected: Any) -> bool:
    return True
