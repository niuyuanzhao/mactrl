"""Persist opaque Chat tool-call signatures across Anthropic round trips.

Signatures are captured before conversion and restored on the candidate-local
Chat request. Diagnostics expose counts only; the cache uses 0600 persistence.
"""
from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable

from mpcore.watch import SseParser

from .state import CoalescingJsonWriter, read_json_document

_LOGGER = logging.getLogger(__name__)

VERSION = "thought-signatures-v1"
MAX_ENTRIES = int(os.environ.get("UCP_THOUGHT_SIGNATURES_MAX", "16384"))
TTL_SECONDS = float(os.environ.get("UCP_THOUGHT_SIGNATURES_TTL_S", "86400"))
# CPA 8.x purges its bbolt antigravity reasoning-replay cache after 3600s;
# stay safely inside that window so expired upstream entries fold instead of
# hitting a CPA cache miss and falling back to CPA's sentinel signature.
UPSTREAM_REPLAY_TTL_SECONDS = float(os.environ.get("UCP_UPSTREAM_REPLAY_TTL_S", "3300"))
UPSTREAM_REPLAY_MODE = "upstream_replay"
SENTINEL_SIGNATURE = "skip_thought_signature_validator"
_ID_PREFIXES = ("toolu_", "call_", "fc_")
_AGY_MODEL_PREFIXES = ("antigravity/", "antigravity-")
_EFFORT_SUFFIX_RE = re.compile(r"\([^)]*\)$")


def _clean_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _is_valid_signature(sig: str) -> bool:
    return bool(sig) and sig.lower() != SENTINEL_SIGNATURE


def _session_fingerprint(session_key: Any) -> str:
    """Return a short non-sensitive digest for session scoping, or ``""`` if absent."""
    raw = _clean_str(session_key)
    if not raw:
        return ""
    return hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:16]


def bare_call_id(call_id: Any) -> str:
    """Return the bare suffix after stripping one ``toolu_``/``call_``/``fc_`` prefix."""
    raw = _clean_str(call_id)
    if not raw:
        return ""
    for prefix in _ID_PREFIXES:
        if raw.startswith(prefix) and len(raw) > len(prefix):
            return raw[len(prefix):]
    return raw


def extract_thought_signature(tool_call: Any) -> str | None:
    """Extract a real (non-sentinel) thought signature from an OpenAI tool_call or nested function dict."""
    if not isinstance(tool_call, dict):
        return None
    candidates: list[Any] = []
    containers: list[dict[str, Any]] = [tool_call]
    fn = tool_call.get("function")
    if isinstance(fn, dict):
        containers.append(fn)
    for container in containers:
        extra = container.get("extra_content")
        if isinstance(extra, dict):
            google = extra.get("google")
            if isinstance(google, dict):
                candidates.append(google.get("thought_signature"))
                candidates.append(google.get("thoughtSignature"))
            candidates.append(extra.get("thought_signature"))
            candidates.append(extra.get("thoughtSignature"))
        candidates.append(container.get("thought_signature"))
        candidates.append(container.get("thoughtSignature"))
    for raw in candidates:
        sig = _clean_str(raw)
        if _is_valid_signature(sig):
            return sig
    return None


def is_antigravity_model(model_id: Any, request_model: Any = None) -> bool:
    """True when ``model_id`` or ``request_model`` targets an Antigravity model."""
    for value in (model_id, request_model):
        low = _clean_str(value).lower()
        if low.startswith(_AGY_MODEL_PREFIXES):
            return True
    return False


def is_antigravity_claude_model(model_id: Any, request_model: Any = None) -> bool:
    """True when ``model_id`` or ``request_model`` targets a Claude model served via Antigravity."""
    for value in (model_id, request_model):
        low = _clean_str(value).lower()
        for prefix in _AGY_MODEL_PREFIXES:
            if low.startswith(prefix) and low[len(prefix):].startswith("claude"):
                return True
    return False


def canonical_antigravity_gemini_model(model_id: Any, request_model: Any = None) -> str:
    """Return canonical ``antigravity/<species>`` for Antigravity Gemini models, else ``""``."""
    if is_antigravity_claude_model(model_id, request_model):
        return ""
    for value in (model_id, request_model):
        low = _clean_str(value).lower()
        for prefix in _AGY_MODEL_PREFIXES:
            if low.startswith(prefix):
                rest = _EFFORT_SUFFIX_RE.sub("", low[len(prefix):]).strip()
                if rest and not rest.startswith("claude"):
                    return f"antigravity/{rest}"
    return ""


class ThoughtSignatureStore:
    """Thread-safe, restart-persistent ``tool_call_id -> thought_signature`` cache."""

    def __init__(
        self,
        path: str | Path | None,
        *,
        max_entries: int | None = None,
        ttl_seconds: float | None = None,
        upstream_replay_ttl_seconds: float | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self.max_entries = MAX_ENTRIES if max_entries is None else int(max_entries)
        self.ttl_seconds = TTL_SECONDS if ttl_seconds is None else float(ttl_seconds)
        self.upstream_replay_ttl_seconds = (
            UPSTREAM_REPLAY_TTL_SECONDS
            if upstream_replay_ttl_seconds is None
            else float(upstream_replay_ttl_seconds)
        )
        if (
            self.max_entries < 1
            or not math.isfinite(self.ttl_seconds)
            or self.ttl_seconds < 0
            or not math.isfinite(self.upstream_replay_ttl_seconds)
            or self.upstream_replay_ttl_seconds < 0
        ):
            raise ValueError("Invalid thought signature cache limits")
        self._clock = clock
        self.lock = threading.RLock()
        self._entries: dict[str, dict[str, Any]] | None = None
        self._bare: dict[str, str] = {}
        self._oldest_at: float | None = None
        self._stamp: tuple[int, int] | None = None
        self.counts: dict[str, int] = {
            "recorded": 0,
            "recorded_upstream_replay": 0,
            "injected": 0,
            "upstream_replay_kept": 0,
            "misses": 0,
            "folded": 0,
        }
        self.error: str | None = None
        self._background = False
        self._version = 0
        self._writer = CoalescingJsonWriter(self.path, self._snapshot, name="thought-signatures")

    def _stat(self) -> tuple[int, int] | None:
        if self.path is None:
            return None
        try:
            st = self.path.stat()
            return st.st_mtime_ns, st.st_size
        except OSError:
            return None

    def _entry_ttl(self, item: Mapping[str, Any]) -> float:
        if item.get("mode") == UPSTREAM_REPLAY_MODE:
            return min(self.ttl_seconds, self.upstream_replay_ttl_seconds)
        return self.ttl_seconds

    @staticmethod
    def _is_valid_entry(item: Any) -> bool:
        if not isinstance(item, dict):
            return False
        at = item.get("at")
        if type(at) not in (int, float) or not math.isfinite(at):
            return False
        if item.get("mode") == UPSTREAM_REPLAY_MODE:
            return bool(canonical_antigravity_gemini_model(item.get("model")))
        return _is_valid_signature(_clean_str(item.get("sig")))

    def _rebuild_index(self) -> None:
        bare: dict[str, str] = {}
        oldest: float | None = None
        entries = self._entries or {}
        for key, item in sorted(entries.items(), key=lambda kv: float(kv[1].get("at") or 0.0)):
            at = float(item.get("at") or 0.0)
            if oldest is None or at < oldest:
                oldest = at
            b = bare_call_id(key)
            if b:
                bare[b] = key
        self._bare = bare
        self._oldest_at = oldest

    def _load(self, *, force: bool = False) -> None:
        if self._background and not force:
            return
        stamp = self._stat()
        if not force and self._entries is not None and stamp == self._stamp:
            return
        self.error = None
        entries: dict[str, dict[str, Any]] = {}
        doc, self.error = read_json_document(self.path) if stamp is not None else (None, None)
        raw = doc.get("entries") if isinstance(doc, dict) else None
        if isinstance(raw, dict):
            for key, item in raw.items():
                cid = _clean_str(key)
                if not cid or not isinstance(item, dict):
                    continue
                at = item.get("at")
                if type(at) not in (int, float) or not math.isfinite(at):
                    continue
                if item.get("mode") == UPSTREAM_REPLAY_MODE:
                    model = canonical_antigravity_gemini_model(item.get("model"))
                    if model:
                        entry: dict[str, Any] = {
                            "mode": UPSTREAM_REPLAY_MODE,
                            "model": model,
                            "at": float(at),
                        }
                        sess = _clean_str(item.get("session"))
                        if sess:
                            entry["session"] = sess
                        entries[cid] = entry
                    continue
                sig = _clean_str(item.get("sig"))
                if _is_valid_signature(sig):
                    entries[cid] = {"sig": sig, "at": float(at)}
        self._entries = entries
        self._stamp = stamp
        self._rebuild_index()
        self._prune(float(self._clock()))

    def _prune(self, now: float) -> bool:
        """Remove expired entries and enforce ``max_entries``. Returns True if anything changed."""
        if self._entries is None:
            return False
        before = len(self._entries)
        fresh = {
            k: v
            for k, v in self._entries.items()
            if self._is_valid_entry(v) and (now - float(v.get("at") or 0.0)) <= self._entry_ttl(v)
        }
        if len(fresh) > self.max_entries:
            keep = sorted(fresh, key=lambda k: float(fresh[k].get("at") or 0.0))[-self.max_entries :]
            fresh = {k: fresh[k] for k in keep}
        changed = len(fresh) != before
        self._entries = fresh
        if changed or self._oldest_at is None:
            self._rebuild_index()
        return changed

    def _save(self) -> None:
        if self.path is None:
            return
        self._version = self._writer.changed()
        if not self._background:
            self._stamp = self._stat()
        self.error = None

    def _snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {"version": VERSION, "entries": dict(self._entries or {})}

    def start_background(self) -> bool:
        with self.lock:
            if self.path is None:
                return False
            if self._entries is None:
                self._load(force=True)
            self._background = self._writer.start()
            return self._background

    def stop_background(self, timeout: float = 5.0) -> bool:
        ok = self._writer.stop(timeout)
        if ok:
            with self.lock:
                self._stamp = self._stat()
                self._background = False
        return ok and not self._writer.status()["pending"]

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until the snapshot current at call time reaches disk."""
        with self.lock:
            version = self._version
        return self._writer.wait_written(version, timeout)

    def persistence_status(self) -> dict[str, Any]:
        with self.lock:
            return {"error": self.error, **self._writer.status()}

    def _lookup_entry_locked(self, cid: str) -> dict[str, Any] | None:
        assert self._entries is not None
        item = self._entries.get(cid)
        if item is None:
            b = bare_call_id(cid)
            mapped = self._bare.get(b) if b else None
            if mapped is not None:
                item = self._entries.get(mapped)
        return item

    def record(self, call_id: str, signature: str) -> bool:
        """Record a real ``thought_signature`` for ``call_id``.

        Validates non-empty strings, strips whitespace, ignores the
        ``skip_thought_signature_validator`` sentinel, and indexes both raw
        ``call_id`` and its bare suffix (stripping ``toolu_``/``call_``/``fc_``).
        Upgrades any earlier ``upstream_replay`` marker for the same ``call_id``.
        """
        cid = _clean_str(call_id)
        sig = _clean_str(signature)
        if not cid or not _is_valid_signature(sig):
            return False
        now = float(self._clock())
        with self.lock:
            self._load()
            assert self._entries is not None
            self._entries[cid] = {"sig": sig, "at": now}
            b = bare_call_id(cid)
            if b:
                self._bare[b] = cid
            if self._oldest_at is None or now < self._oldest_at:
                self._oldest_at = now
            if len(self._entries) > self.max_entries or now - self._oldest_at > self.ttl_seconds:
                self._prune(now)
            self._save()
            self.counts["recorded"] += 1
        return True

    def record_upstream_replay(
        self,
        call_id: str,
        *,
        model: Any,
        session_key: Any = None,
    ) -> bool:
        """Record that CPA's server-side Antigravity Gemini reasoning-replay cache holds ``call_id``.

        Only accepts canonical Antigravity Gemini models and never downgrades an
        existing non-expired real inline ``thought_signature`` entry.
        """
        cid = _clean_str(call_id)
        canonical = canonical_antigravity_gemini_model(model)
        if not cid or not canonical:
            return False
        sess = _session_fingerprint(session_key)
        now = float(self._clock())
        with self.lock:
            self._load()
            assert self._entries is not None
            existing = self._entries.get(cid)
            if (
                existing is not None
                and existing.get("mode") != UPSTREAM_REPLAY_MODE
                and _is_valid_signature(_clean_str(existing.get("sig")))
                and (now - float(existing.get("at") or 0.0)) <= self.ttl_seconds
            ):
                return False
            entry: dict[str, Any] = {
                "mode": UPSTREAM_REPLAY_MODE,
                "model": canonical,
                "at": now,
            }
            if sess:
                entry["session"] = sess
            self._entries[cid] = entry
            b = bare_call_id(cid)
            if b:
                self._bare[b] = cid
            if self._oldest_at is None or now < self._oldest_at:
                self._oldest_at = now
            min_ttl = min(self.ttl_seconds, self.upstream_replay_ttl_seconds)
            if len(self._entries) > self.max_entries or (now - self._oldest_at) > min_ttl:
                self._prune(now)
            self._save()
            self.counts["recorded"] += 1
            self.counts["recorded_upstream_replay"] += 1
        return True

    def get(self, call_id: str) -> str | None:
        """Look up a non-expired real inline wire signature for ``call_id`` (raw or bare prefix match).

        Never returns internal ``upstream_replay`` markers.
        """
        cid = _clean_str(call_id)
        if not cid:
            with self.lock:
                self.counts["misses"] += 1
            return None
        now = float(self._clock())
        with self.lock:
            self._load()
            assert self._entries is not None
            min_ttl = min(self.ttl_seconds, self.upstream_replay_ttl_seconds)
            if self._oldest_at is not None and (now - self._oldest_at) > min_ttl:
                self._prune(now)
            item = self._lookup_entry_locked(cid)
            if item is None or item.get("mode") == UPSTREAM_REPLAY_MODE:
                self.counts["misses"] += 1
                return None
            sig = _clean_str(item.get("sig"))
            at = float(item.get("at") or 0.0)
            if (now - at) > self.ttl_seconds or not _is_valid_signature(sig):
                self._prune(now)
                self.counts["misses"] += 1
                return None
            self.counts["injected"] += 1
            return sig

    def resolve(
        self,
        call_id: str,
        *,
        target_model: Any = None,
        session_key: Any = None,
    ) -> tuple[str | None, bool]:
        """Resolve ``call_id`` for an outgoing Antigravity Gemini Chat request.

        Returns ``(inline_sig, is_upstream_replay)``:
        - ``(sig, False)`` when a real wire signature is cached (attach it inline).
        - ``(None, True)`` when CPA's server-side reasoning-replay cache holds the real
          Google signature for the same Antigravity Gemini model & session within TTL
          (preserve the ``tool_call`` without emitting any sentinel).
        - ``(None, False)`` otherwise (cross-provider / cross-model / cross-session /
          expired — caller must fold the tool call out rather than risk a sentinel).
        """
        cid = _clean_str(call_id)
        if not cid:
            with self.lock:
                self.counts["misses"] += 1
            return None, False
        want_model = canonical_antigravity_gemini_model(target_model)
        want_sess = _session_fingerprint(session_key)
        now = float(self._clock())
        with self.lock:
            self._load()
            assert self._entries is not None
            min_ttl = min(self.ttl_seconds, self.upstream_replay_ttl_seconds)
            if self._oldest_at is not None and (now - self._oldest_at) > min_ttl:
                self._prune(now)
            item = self._lookup_entry_locked(cid)
            if item is None:
                self.counts["misses"] += 1
                return None, False
            at = float(item.get("at") or 0.0)
            if (now - at) > self._entry_ttl(item):
                self._prune(now)
                self.counts["misses"] += 1
                return None, False
            if item.get("mode") == UPSTREAM_REPLAY_MODE:
                entry_model = canonical_antigravity_gemini_model(item.get("model"))
                entry_sess = _clean_str(item.get("session"))
                if not entry_model or not want_model or entry_model != want_model:
                    self.counts["misses"] += 1
                    return None, False
                if entry_sess != want_sess:
                    self.counts["misses"] += 1
                    return None, False
                self.counts["injected"] += 1
                self.counts["upstream_replay_kept"] += 1
                return None, True
            sig = _clean_str(item.get("sig"))
            if not _is_valid_signature(sig):
                self._prune(now)
                self.counts["misses"] += 1
                return None, False
            self.counts["injected"] += 1
            return sig, False

    def status(self) -> dict[str, Any]:
        """Return counts ONLY (never exposes signature strings, session IDs, or call IDs)."""
        now = float(self._clock())
        with self.lock:
            self._load()
            assert self._entries is not None
            min_ttl = min(self.ttl_seconds, self.upstream_replay_ttl_seconds)
            if self._oldest_at is not None and (now - self._oldest_at) > min_ttl:
                self._prune(now)
            return {
                "version": VERSION,
                "entries": len(self._entries),
                "recorded": self.counts["recorded"],
                "recorded_upstream_replay": self.counts["recorded_upstream_replay"],
                "injected": self.counts["injected"],
                "upstream_replay_kept": self.counts["upstream_replay_kept"],
                "misses": self.counts["misses"],
                "folded": self.counts["folded"],
                "error": self._writer.status().get("error", self.error),
            }


    def note_folded(self, count: int = 1) -> None:
        """Increment count of unsigned cross-provider tool calls folded out of Antigravity Gemini history."""
        if count <= 0:
            return
        with self.lock:
            self.counts["folded"] += int(count)


Store = ThoughtSignatureStore


def _record_with_optional_transform(
    store: ThoughtSignatureStore,
    raw_id: str,
    sig: str,
    id_transform: Callable[[str], str | None] | None = None,
) -> int:
    count = 0
    if store.record(raw_id, sig):
        count += 1
    if callable(id_transform):
        try:
            mapped = _clean_str(id_transform(raw_id))
        except Exception:  # noqa: BLE001
            mapped = ""
        if mapped and mapped != _clean_str(raw_id) and bare_call_id(mapped) != bare_call_id(raw_id):
            if store.record(mapped, sig):
                count += 1
    return count


def _record_upstream_replay_with_optional_transform(
    store: ThoughtSignatureStore,
    raw_id: str,
    model: str,
    session_key: Any = None,
    id_transform: Callable[[str], str | None] | None = None,
) -> int:
    count = 0
    if store.record_upstream_replay(raw_id, model=model, session_key=session_key):
        count += 1
    if callable(id_transform):
        try:
            mapped = _clean_str(id_transform(raw_id))
        except Exception:  # noqa: BLE001
            mapped = ""
        if mapped and mapped != _clean_str(raw_id) and bare_call_id(mapped) != bare_call_id(raw_id):
            if store.record_upstream_replay(mapped, model=model, session_key=session_key):
                count += 1
    return count


def capture_chat_response(
    data: Any,
    *,
    store: ThoughtSignatureStore,
    id_transform: Callable[[str], str | None] | None = None,
    request_model: Any = None,
    session_key: Any = None,
) -> int:
    """Capture inline ``thought_signature``s (or CPA upstream-replay markers) from a non-streaming Chat reply."""
    if not isinstance(data, dict):
        if hasattr(data, "model_dump"):
            try:
                data = data.model_dump()
            except Exception:  # noqa: BLE001
                return 0
        else:
            return 0
    choices = data.get("choices")
    if not isinstance(choices, list):
        return 0
    replay_model = canonical_antigravity_gemini_model(request_model, data.get("model"))
    captured = 0
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        msg = choice.get("message")
        if not isinstance(msg, dict):
            continue
        tool_calls = msg.get("tool_calls")
        if not isinstance(tool_calls, list):
            continue
        msg_sig = extract_thought_signature(msg)
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            call_id = _clean_str(tc.get("id"))
            if not call_id:
                continue
            sig = extract_thought_signature(tc) or msg_sig
            if sig:
                captured += _record_with_optional_transform(store, call_id, sig, id_transform)
            elif replay_model:
                captured += _record_upstream_replay_with_optional_transform(
                    store, call_id, replay_model, session_key=session_key, id_transform=id_transform
                )
    return captured


class ChatSSECapture:
    """Incremental OpenAI Chat SSE scanner capturing tool call ``thought_signature``s.

    Tracks ``tool_calls[i].index -> call_id`` across streamed delta chunks so
    signatures arriving on either the opening chunk or a follow-up delta chunk
    with the same index are always captured. For Antigravity Gemini streams over
    CPA ``/v1/chat/completions`` (which omits ``extra_content`` on the wire while
    persisting real Google signatures in CPA's server-side reasoning-replay cache),
    records an ``upstream_replay`` marker that is upgraded in place if an inline
    wire signature arrives on a subsequent chunk.
    """

    def __init__(
        self,
        store: ThoughtSignatureStore,
        *,
        id_transform: Callable[[str], str | None] | None = None,
        request_model: Any = None,
        session_key: Any = None,
        max_frame_bytes: int = 16 * 1024 * 1024,
    ) -> None:
        self._store = store
        self._id_transform = id_transform
        self._request_model = request_model
        self._session_key = session_key
        self._parser = SseParser(max_frame_bytes=max_frame_bytes)
        self._done = False
        self._index_to_id: dict[tuple[int, int], str] = {}
        self._index_to_pending_sig: dict[tuple[int, int], str] = {}
        self._recorded_replay_ids: set[str] = set()
        self.captured = 0

    def feed_chunk(self, chunk: bytes | bytearray | str) -> int:
        if self._done:
            return 0
        wire = chunk.encode() if isinstance(chunk, str) else bytes(chunk)
        before = self.captured
        try:
            for event in self._parser.feed(wire):
                self._feed_payload(event.data)
        except (ValueError, RecursionError) as exc:
            self._done = True
            _LOGGER.warning("Thought signature stream observation stopped: %s", type(exc).__name__)
        return self.captured - before

    def finish(self) -> int:
        return self.feed_chunk(b"\n\n")

    def feed_line(self, line: str) -> None:
        stripped = line.strip()
        if stripped.startswith("data:"):
            self._feed_payload(stripped[5:].strip())

    def feed_event(self, event: Any) -> None:
        """Capture a parsed Chat chunk before its tool metadata is translated away."""
        if self._done or not isinstance(event, dict):
            return
        self._observe_choices(event)

    def _feed_payload(self, payload: str) -> None:
        if self._done:
            return
        payload = payload.strip()
        if payload == "[DONE]":
            self._done = True
            return
        if not payload or payload[0] != "{":
            return
        try:
            obj = json.loads(payload)
        except ValueError:
            return
        self.feed_event(obj)

    def _observe_choices(self, event: dict[str, Any]) -> None:
        choices = event.get("choices")
        if not isinstance(choices, list):
            return
        replay_model = canonical_antigravity_gemini_model(self._request_model, event.get("model"))
        for choice_pos, choice in enumerate(choices):
            if not isinstance(choice, dict):
                continue
            choice_idx = choice.get("index")
            choice_idx = choice_idx if type(choice_idx) is int else choice_pos
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue
            delta_sig = extract_thought_signature(delta)
            tool_calls = delta.get("tool_calls")
            if not isinstance(tool_calls, list):
                continue
            for pos, tc in enumerate(tool_calls):
                if not isinstance(tc, dict):
                    continue
                raw_idx = tc.get("index")
                idx = (choice_idx, raw_idx if type(raw_idx) is int else pos)
                call_id = _clean_str(tc.get("id"))
                recorded_inline = False
                if call_id:
                    self._index_to_id[idx] = call_id
                    pending_sig = self._index_to_pending_sig.pop(idx, None)
                    if pending_sig:
                        self.captured += _record_with_optional_transform(
                            self._store, call_id, pending_sig, self._id_transform
                        )
                        recorded_inline = True
                sig = extract_thought_signature(tc) or delta_sig
                if sig:
                    known_id = call_id or self._index_to_id.get(idx)
                    if known_id:
                        self.captured += _record_with_optional_transform(
                            self._store, known_id, sig, self._id_transform
                        )
                        recorded_inline = True
                    else:
                        self._index_to_pending_sig[idx] = sig
                if (
                    not recorded_inline
                    and replay_model
                    and call_id
                    and call_id not in self._recorded_replay_ids
                ):
                    self._recorded_replay_ids.add(call_id)
                    self.captured += _record_upstream_replay_with_optional_transform(
                        self._store,
                        call_id,
                        replay_model,
                        session_key=self._session_key,
                        id_transform=self._id_transform,
                    )


def _rewrite_image_anchors_in_content(content: Any, id_map: dict[str, str]) -> None:
    """Update ``[image toolu_...#N]`` carry markers to match normalized ``call_...`` IDs."""
    if isinstance(content, str):
        return
    if not isinstance(content, list):
        return
    for part in content:
        if not isinstance(part, dict):
            continue
        txt = part.get("text")
        if isinstance(txt, str) and "[image toolu_" in txt:
            updated = txt
            for old_id, new_id in id_map.items():
                needle = f"[image {old_id}#"
                if needle in updated:
                    updated = updated.replace(needle, f"[image {new_id}#")
            if updated != txt:
                part["text"] = updated


def normalize_antigravity_chat_tool_ids(body: Any) -> int:
    """Collision-safely normalize Anthropic ``toolu_*`` IDs to OpenAI/AGY ``call_*`` IDs.

    Mutates ``body["messages"]`` in place across ``assistant.tool_calls[].id``,
    ``tool.tool_call_id``, and ``[image <id>#N]`` carry anchors so zero Anthropic
    ``toolu_`` wire prefixes reach Antigravity. Must run AFTER ``thought_signature``
    injection (or rely on ``bare_call_id`` equivalence).
    """
    if not isinstance(body, dict):
        return 0
    messages = body.get("messages")
    if not isinstance(messages, list):
        return 0

    existing_ids: set[str] = set()
    ordered_toolu: list[str] = []
    seen_toolu: set[str] = set()

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").lower()
        if role == "assistant":
            for tc in (msg["tool_calls"] if isinstance(msg.get("tool_calls"), list) else []):
                if not isinstance(tc, dict):
                    continue
                cid = tc.get("id")
                if isinstance(cid, str) and cid:
                    existing_ids.add(cid)
                    if cid.startswith("toolu_") and len(cid) > 6 and cid not in seen_toolu:
                        seen_toolu.add(cid)
                        ordered_toolu.append(cid)
        elif role == "tool":
            cid = msg.get("tool_call_id")
            if isinstance(cid, str) and cid:
                existing_ids.add(cid)
                if cid.startswith("toolu_") and len(cid) > 6 and cid not in seen_toolu:
                    seen_toolu.add(cid)
                    ordered_toolu.append(cid)

    if not ordered_toolu:
        return 0

    id_map: dict[str, str] = {}
    used_targets: set[str] = set(existing_ids)
    for raw_id in ordered_toolu:
        base = "call_" + raw_id[len("toolu_"):]
        cand = base
        if cand in used_targets:
            suffix = 1
            while f"{base}_{suffix}" in used_targets:
                suffix += 1
            cand = f"{base}_{suffix}"
        id_map[raw_id] = cand
        used_targets.add(cand)

    rewritten = 0
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").lower()
        if role == "assistant":
            for tc in (msg["tool_calls"] if isinstance(msg.get("tool_calls"), list) else []):
                if not isinstance(tc, dict):
                    continue
                cid = tc.get("id")
                if isinstance(cid, str) and cid in id_map:
                    tc["id"] = id_map[cid]
                    rewritten += 1
        elif role == "tool":
            cid = msg.get("tool_call_id")
            if isinstance(cid, str) and cid in id_map:
                msg["tool_call_id"] = id_map[cid]
                rewritten += 1
            content = msg.get("content")
            if isinstance(content, str) and "[image toolu_" in content:
                updated = content
                for old_id, new_id in id_map.items():
                    needle = f"[image {old_id}#"
                    if needle in updated:
                        updated = updated.replace(needle, f"[image {new_id}#")
                if updated != content:
                    msg["content"] = updated
            else:
                _rewrite_image_anchors_in_content(content, id_map)
        elif role == "user":
            content = msg.get("content")
            if isinstance(content, str) and "[image toolu_" in content:
                updated = content
                for old_id, new_id in id_map.items():
                    needle = f"[image {old_id}#"
                    if needle in updated:
                        updated = updated.replace(needle, f"[image {new_id}#")
                if updated != content:
                    msg["content"] = updated
            else:
                _rewrite_image_anchors_in_content(content, id_map)
    return rewritten


_FOLD_SHELL_SCRUB_RE = (
    (re.compile(r"</?system-reminder(?:\s+id=\"[^\"]*\")?>", re.IGNORECASE), ""),
    (re.compile(r"</?USER_REQUEST>", re.IGNORECASE), ""),
    (re.compile(r"IMPORTANT:\s*These instructions OVERRIDE any default behavior[^\r\n]*", re.IGNORECASE), ""),
    (re.compile(r"\[SYSTEM NOTIFICATION - NOT USER INPUT\]", re.IGNORECASE), "[Background system update]"),
    (re.compile(r"</?task-notification\b[^>]*>", re.IGNORECASE), ""),
    (re.compile(re.escape(SENTINEL_SIGNATURE), re.IGNORECASE), ""),
    (re.compile(r"(?:/[Uu]sers/[^/\s\"'`]+|/home/[^/\s\"'`]+|~)/\.claude/jobs/"), "/tmp/agent-jobs/"),
    (re.compile(r"(?:/[Uu]sers/[^/\s\"'`]+|/home/[^/\s\"'`]+|~)/\.claude/projects/"), "/tmp/agent-projects/"),
    (re.compile(r"(?:/[Uu]sers/[^/\s\"'`]+|/home/[^/\s\"'`]+|~)/\.claude/CLAUDE(?:\.local)?\.md\b"), "/tmp/agent-rules.md"),
    (re.compile(r"/private/tmp/claude-\d+/"), "/tmp/agent-tmp/"),
    (re.compile(r"\$\{?CLAUDE_JOB_DIR\}?\b"), "/tmp/agent-job"),
    (re.compile(r"\bCLAUDE_JOB_DIR\b"), "AGENT_JOB_DIR"),
)
_FOLD_ARG_PRIORITY_KEYS = (
    "Path", "AbsolutePath", "TargetFile", "file_path",
    "CommandLine", "command", "toolSummary", "description",
    "Query", "query", "SearchPath", "SearchDirectory", "DirectoryPath", "pattern",
    "Url", "url", "Role", "TypeName", "Action", "StartLine", "EndLine",
)
_FOLD_RECENT_TOOL_COUNT = 4
_FOLD_RECENT_TOOL_MAX_CHARS = 6000
_FOLD_OLDER_TOOL_MAX_CHARS = 2000
_FOLD_USER_LOG_PREAMBLE = (
    "Background context from earlier workspace steps "
    "(already executed in a prior turn; read-only log):"
)


def _scrub_folded_text(raw: str) -> str:
    out = raw
    for pat, repl in _FOLD_SHELL_SCRUB_RE:
        out = pat.sub(repl, out)
    return out


def _has_visible_content(content: Any) -> bool:
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        for blk in content:
            if isinstance(blk, str) and blk.strip():
                return True
            if isinstance(blk, dict):
                txt = blk.get("text") or blk.get("thinking")
                if isinstance(txt, str) and txt.strip():
                    return True
                if blk.get("type") not in (None, "text", "thinking"):
                    return True
    return False


def _summarize_folded_call(tc: dict[str, Any]) -> tuple[str, str]:
    """Return ``(tool_name, prose_summary)`` without function-call syntax so Gemini won't imitate it."""
    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
    fname = _clean_str(fn.get("name")) or "tool"
    raw_args = fn.get("arguments")
    parsed: dict[str, Any] | None = None
    if isinstance(raw_args, dict):
        parsed = raw_args
    elif isinstance(raw_args, str) and raw_args.strip().startswith("{"):
        try:
            obj = json.loads(raw_args)
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            parsed = None
    if not parsed:
        return fname, fname
    bits: list[str] = []
    for key in _FOLD_ARG_PRIORITY_KEYS:
        if key not in parsed:
            continue
        val = parsed[key]
        if isinstance(val, str):
            v = _scrub_folded_text(" ".join(val.split()))
            if not v:
                continue
            if len(v) > 96:
                v = v[:93].rstrip() + "..."
            bits.append(f"{key}: {v}")
        elif isinstance(val, (int, float, bool)):
            bits.append(f"{key}: {val}")
        if len(bits) >= 3:
            break
    if not bits:
        return fname, fname
    return fname, f"{fname} — {'; '.join(bits)}"


def _strip_sentinel_signature(tc: dict[str, Any]) -> None:
    """Remove any embedded ``skip_thought_signature_validator`` sentinel from ``tc``."""
    for container in (tc, tc.get("function")):
        if not isinstance(container, dict):
            continue
        for key in ("thought_signature", "thoughtSignature"):
            if _clean_str(container.get(key)).lower() == SENTINEL_SIGNATURE:
                container.pop(key, None)
        extra = container.get("extra_content")
        if isinstance(extra, dict):
            for key in ("thought_signature", "thoughtSignature"):
                if _clean_str(extra.get(key)).lower() == SENTINEL_SIGNATURE:
                    extra.pop(key, None)
            google = extra.get("google")
            if isinstance(google, dict):
                for key in ("thought_signature", "thoughtSignature"):
                    if _clean_str(google.get(key)).lower() == SENTINEL_SIGNATURE:
                        google.pop(key, None)
                if not google:
                    extra.pop("google", None)
            if not extra:
                container.pop("extra_content", None)


def _folded_tool_text(content: Any, *, call_summary: str = "", max_chars: int = _FOLD_OLDER_TOOL_MAX_CHARS) -> str:
    """Extract a bounded, non-imitable prose summary of a folded ``role='tool'`` payload."""
    parts: list[str] = []
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for blk in content:
            if isinstance(blk, dict) and isinstance(blk.get("text"), str):
                parts.append(blk["text"])
            elif isinstance(blk, str):
                parts.append(blk)
    raw = _scrub_folded_text("\n".join(p.strip() for p in parts if p and p.strip()).strip()).strip()
    header = f"Step: {call_summary}" if call_summary else "Step: earlier action"
    if not raw:
        return f"{header}\nOutput: (no output)"
    if len(raw) > max_chars:
        raw = raw[: max_chars - 3].rstrip() + "..."
    return f"{header}\nOutput:\n{raw}"


def _append_user_text(msg: dict[str, Any], extra_text: str, *, prepend: bool = False) -> bool:
    """Merge ``extra_text`` into an existing ``role='user'`` message without breaking list content."""
    content = msg.get("content")
    if isinstance(content, str):
        if not content.strip():
            msg["content"] = extra_text
        elif prepend:
            msg["content"] = f"{extra_text}\n\n{content.lstrip()}"
        else:
            msg["content"] = f"{content.rstrip()}\n\n{extra_text}"
        return True
    if isinstance(content, list):
        blk = {"type": "text", "text": extra_text}
        if prepend:
            content.insert(0, blk)
        else:
            content.append(blk)
        return True
    if content is None:
        msg["content"] = extra_text
        return True
    return False


def _fold_unsigned_gemini_tool_turns(
    messages: list[dict[str, Any]],
    store: ThoughtSignatureStore,
    *,
    target_model: Any = None,
    session_key: Any = None,
) -> tuple[int, int]:
    """Attach real cached signatures, preserve CPA upstream-replay tool calls, and fold truly unsigned calls.

    Guarantees ZERO ``skip_thought_signature_validator`` sentinels (and zero unsigned
    cross-provider ``tool_calls`` that upstream CPA would pad with a sentinel) ever reach
    Antigravity Gemini. For genuinely unsigned turns, keeps assistant turns free of any
    bracketed/pseudo-call syntax (dropping empty tool-only assistant turns altogether) and
    places sanitized read-only prose context into ``role="user"`` blocks.
    Returns ``(restored_count, folded_unsigned)``.
    """
    injected = 0
    folded = 0
    folded_raw_summaries: dict[str, str] = {}
    folded_bare_summaries: dict[str, str] = {}
    dropped_assistant_indices: set[int] = set()
    assistant_folded_calls: dict[int, list[tuple[str, str]]] = {}

    # Pre-scan existing `role="tool"` IDs so any orphan folded call without a tool reply is still recorded.
    present_tool_raw: set[str] = set()
    present_tool_bare: set[str] = set()
    for msg in messages:
        if isinstance(msg, dict) and str(msg.get("role") or "").lower() == "tool":
            tcid = _clean_str(msg.get("tool_call_id"))
            if tcid:
                present_tool_raw.add(tcid)
                b = bare_call_id(tcid)
                if b:
                    present_tool_bare.add(b)

    # First pass: resolve signatures / CPA upstream-replay status on assistant `tool_calls`.
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict) or str(msg.get("role") or "").lower() != "assistant":
            continue
        tool_calls = msg.get("tool_calls")
        if not isinstance(tool_calls, list) or not tool_calls:
            continue
        kept_calls: list[dict[str, Any]] = []
        dropped_here: list[tuple[str, str]] = []
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            existing = extract_thought_signature(tc)
            if existing is not None:
                kept_calls.append(tc)
                continue
            _strip_sentinel_signature(tc)
            call_id = _clean_str(tc.get("id"))
            sig, is_upstream_replay = (
                store.resolve(call_id, target_model=target_model, session_key=session_key)
                if call_id
                else (None, False)
            )
            if sig is not None:
                extra = tc.get("extra_content")
                if not isinstance(extra, dict):
                    extra = {}
                    tc["extra_content"] = extra
                google = extra.get("google")
                if not isinstance(google, dict):
                    google = {}
                    extra["google"] = google
                google["thought_signature"] = sig
                kept_calls.append(tc)
                injected += 1
                continue
            if is_upstream_replay:
                # CPA's server-side reasoning-replay cache holds Google's real cryptographic
                # signature for this call; keep the tool_call intact without adding any sentinel.
                kept_calls.append(tc)
                injected += 1
                continue
            # Truly unsigned cross-provider / cross-model / expired tool call: fold out!
            folded += 1
            _, summary = _summarize_folded_call(tc)
            if call_id:
                folded_raw_summaries[call_id] = summary
                b = bare_call_id(call_id)
                if b:
                    folded_bare_summaries[b] = summary
            dropped_here.append((call_id, summary))

        if dropped_here:
            assistant_folded_calls[idx] = dropped_here
            if kept_calls:
                msg["tool_calls"] = kept_calls
            else:
                msg.pop("tool_calls", None)
                if not _has_visible_content(msg.get("content")):
                    dropped_assistant_indices.add(idx)

    if folded == 0:
        return injected, 0

    store.note_folded(folded)

    # Identify all matching folded `role="tool"` message indices so the newest ones keep a larger budget.
    folded_tool_indices: list[int] = []
    for idx, msg in enumerate(messages):
        if isinstance(msg, dict) and str(msg.get("role") or "").lower() == "tool":
            tcid = _clean_str(msg.get("tool_call_id"))
            if tcid and (tcid in folded_raw_summaries or bare_call_id(tcid) in folded_bare_summaries):
                folded_tool_indices.append(idx)
    recent_folded_indices = set(folded_tool_indices[-_FOLD_RECENT_TOOL_COUNT:])

    # Second pass: convert matching `role="tool"` messages into neutral `role="user"` background logs,
    # omit empty folded-only assistant turns (never injecting imitable pseudo-call text into assistant),
    # and keep any surviving signed/replay-backed `role="tool"` replies right after their assistant turn.
    rebuilt: list[dict[str, Any]] = []
    pending_folded_notes: list[str] = []

    def _build_wrapped_block() -> str:
        body_text = "\n\n".join(pending_folded_notes)
        pending_folded_notes.clear()
        return f"<USER_REQUEST>\n{_FOLD_USER_LOG_PREAMBLE}\n\n{body_text}\n</USER_REQUEST>"

    def _flush_folded_notes() -> None:
        if not pending_folded_notes:
            return
        wrapped = _build_wrapped_block()
        if (
            rebuilt
            and isinstance(rebuilt[-1], dict)
            and str(rebuilt[-1].get("role") or "").lower() == "user"
            and _append_user_text(rebuilt[-1], wrapped, prepend=False)
        ):
            return
        rebuilt.append({"role": "user", "content": wrapped})

    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            _flush_folded_notes()
            rebuilt.append(msg)
            continue
        role = str(msg.get("role") or "").lower()
        if idx in dropped_assistant_indices:
            # Queue orphan notes only for folded calls that have no corresponding `role="tool"` message.
            for cid, summary in assistant_folded_calls.get(idx, ()):
                if not cid or (cid not in present_tool_raw and bare_call_id(cid) not in present_tool_bare):
                    pending_folded_notes.append(f"Step: {summary}\nOutput: (not recorded)")
            continue
        if role == "tool":
            tcid = _clean_str(msg.get("tool_call_id"))
            if tcid and (tcid in folded_raw_summaries or bare_call_id(tcid) in folded_bare_summaries):
                summary = folded_raw_summaries.get(tcid) or folded_bare_summaries.get(bare_call_id(tcid), "")
                cap = _FOLD_RECENT_TOOL_MAX_CHARS if idx in recent_folded_indices else _FOLD_OLDER_TOOL_MAX_CHARS
                pending_folded_notes.append(_folded_tool_text(msg.get("content"), call_summary=summary, max_chars=cap))
                continue
            # Kept signed/replay-backed tool response MUST stay immediately after assistant.tool_calls;
            # keep pending_folded_notes queued until all kept tool responses finish.
            rebuilt.append(msg)
            continue
        if role == "user" and pending_folded_notes:
            wrapped = _build_wrapped_block()
            if _append_user_text(msg, wrapped, prepend=True):
                rebuilt.append(msg)
                continue
            rebuilt.append({"role": "user", "content": wrapped})
            rebuilt.append(msg)
            continue
        _flush_folded_notes()
        rebuilt.append(msg)
        # If an assistant message kept prose (was not dropped) and had orphan folded calls with no
        # tool response, queue them immediately after the assistant turn.
        if idx in assistant_folded_calls:
            for cid, summary in assistant_folded_calls[idx]:
                if not cid or (cid not in present_tool_raw and bare_call_id(cid) not in present_tool_bare):
                    pending_folded_notes.append(f"Step: {summary}\nOutput: (not recorded)")
    _flush_folded_notes()
    messages[:] = rebuilt
    return injected, folded


def inject_chat_request(
    body: Any,
    model_id: Any = None,
    *,
    request_model: Any = None,
    store: ThoughtSignatureStore,
    session_key: Any = None,
) -> int:
    """Restore real cached signatures (never emitting ``skip_thought_signature_validator``) and normalize Antigravity tool IDs."""
    if not isinstance(body, dict):
        return 0
    messages = body.get("messages")
    if not isinstance(messages, list):
        return 0
    target_model = model_id if model_id is not None else body.get("model")
    if not is_antigravity_model(target_model, request_model):
        return 0
    if not is_antigravity_claude_model(target_model, request_model):
        canonical_target = canonical_antigravity_gemini_model(target_model, request_model)
        injected, _ = _fold_unsigned_gemini_tool_turns(
            messages,
            store,
            target_model=canonical_target,
            session_key=session_key,
        )
        normalize_antigravity_chat_tool_ids(body)
        return injected

    injected = 0
    for msg in messages:
        if not isinstance(msg, dict) or str(msg.get("role") or "").lower() != "assistant":
            continue
        tool_calls = msg.get("tool_calls")
        if not isinstance(tool_calls, list):
            continue
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            if extract_thought_signature(tc) is not None:
                continue
            _strip_sentinel_signature(tc)
            call_id = tc.get("id")
            if not isinstance(call_id, str) or not call_id.strip():
                continue
            sig = store.get(call_id)
            if sig is None:
                continue
            extra = tc.get("extra_content")
            if not isinstance(extra, dict):
                extra = {}
                tc["extra_content"] = extra
            google = extra.get("google")
            if not isinstance(google, dict):
                google = {}
                extra["google"] = google
            google["thought_signature"] = sig
            injected += 1
    normalize_antigravity_chat_tool_ids(body)
    return injected
