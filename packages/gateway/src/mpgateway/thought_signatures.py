"""Persist opaque Chat tool-call signatures across Anthropic round trips.

Signatures are captured before conversion and restored on the candidate-local
Chat request. Diagnostics expose counts only; the cache uses 0600 persistence.
"""
from __future__ import annotations

import atexit
import json
import logging
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable

from mpcore.watch import SseParser

from .state import CoalescingJsonWriter, read_json_document

_LOGGER = logging.getLogger(__name__)

VERSION = "thought-signatures-v1"
MAX_ENTRIES = int(os.environ.get("UCP_THOUGHT_SIGNATURES_MAX", "16384"))
TTL_SECONDS = float(os.environ.get("UCP_THOUGHT_SIGNATURES_TTL_S", "86400"))
SENTINEL_SIGNATURE = "skip_thought_signature_validator"
_ID_PREFIXES = ("toolu_", "call_", "fc_")
_AGY_MODEL_PREFIXES = ("antigravity/", "antigravity-")


def _clean_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _is_valid_signature(sig: str) -> bool:
    return bool(sig) and sig.lower() != SENTINEL_SIGNATURE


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
    """Extract a real (non-sentinel) thought signature from an OpenAI tool_call dict."""
    if not isinstance(tool_call, dict):
        return None
    candidates: list[Any] = []
    extra = tool_call.get("extra_content")
    if isinstance(extra, dict):
        google = extra.get("google")
        if isinstance(google, dict):
            candidates.append(google.get("thought_signature"))
            candidates.append(google.get("thoughtSignature"))
        candidates.append(extra.get("thought_signature"))
        candidates.append(extra.get("thoughtSignature"))
    candidates.append(tool_call.get("thought_signature"))
    candidates.append(tool_call.get("thoughtSignature"))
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


class ThoughtSignatureStore:
    """Thread-safe, restart-persistent ``tool_call_id -> thought_signature`` cache."""

    def __init__(
        self,
        path: str | Path | None,
        *,
        max_entries: int | None = None,
        ttl_seconds: float | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self.max_entries = MAX_ENTRIES if max_entries is None else int(max_entries)
        self.ttl_seconds = TTL_SECONDS if ttl_seconds is None else float(ttl_seconds)
        if self.max_entries < 1 or not math.isfinite(self.ttl_seconds) or self.ttl_seconds < 0:
            raise ValueError("Invalid thought signature cache limits")
        self._clock = clock
        self.lock = threading.RLock()
        self._entries: dict[str, dict[str, Any]] | None = None
        self._bare: dict[str, str] = {}
        self._oldest_at: float | None = None
        self._stamp: tuple[int, int] | None = None
        self.counts: dict[str, int] = {"recorded": 0, "injected": 0, "misses": 0}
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
                sig = _clean_str(item.get("sig"))
                at = item.get("at")
                if _is_valid_signature(sig) and type(at) in (int, float) and math.isfinite(at):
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
            if (now - float(v.get("at") or 0.0)) <= self.ttl_seconds and _is_valid_signature(_clean_str(v.get("sig")))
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

    def record(self, call_id: str, signature: str) -> bool:
        """Record a real ``thought_signature`` for ``call_id``.

        Validates non-empty strings, strips whitespace, ignores the
        ``skip_thought_signature_validator`` sentinel, and indexes both raw
        ``call_id`` and its bare suffix (stripping ``toolu_``/``call_``/``fc_``).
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

    def get(self, call_id: str) -> str | None:
        """Look up a non-expired real signature for ``call_id`` (raw or bare prefix match)."""
        cid = _clean_str(call_id)
        if not cid:
            with self.lock:
                self.counts["misses"] += 1
            return None
        now = float(self._clock())
        with self.lock:
            self._load()
            assert self._entries is not None
            if self._oldest_at is not None and (now - self._oldest_at) > self.ttl_seconds:
                self._prune(now)
            item = self._entries.get(cid)
            if item is None:
                b = bare_call_id(cid)
                mapped = self._bare.get(b) if b else None
                if mapped is not None:
                    item = self._entries.get(mapped)
            if item is None:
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

    def status(self) -> dict[str, Any]:
        """Return counts ONLY (never exposes signature strings or call IDs)."""
        now = float(self._clock())
        with self.lock:
            self._load()
            assert self._entries is not None
            if self._oldest_at is not None and (now - self._oldest_at) > self.ttl_seconds:
                self._prune(now)
            return {
                "version": VERSION,
                "entries": len(self._entries),
                "recorded": self.counts["recorded"],
                "injected": self.counts["injected"],
                "misses": self.counts["misses"],
                "error": self._writer.status().get("error", self.error),
            }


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


def capture_chat_response(
    data: Any,
    *,
    store: ThoughtSignatureStore,
    id_transform: Callable[[str], str | None] | None = None,
) -> int:
    """Capture ``thought_signature`` values from a non-streaming OpenAI Chat response."""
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
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            call_id = _clean_str(tc.get("id"))
            sig = extract_thought_signature(tc)
            if call_id and sig:
                captured += _record_with_optional_transform(store, call_id, sig, id_transform)
    return captured


class ChatSSECapture:
    """Incremental OpenAI Chat SSE scanner capturing tool call ``thought_signature``s.

    Tracks ``tool_calls[i].index -> call_id`` across streamed delta chunks so
    signatures arriving on either the opening chunk or a follow-up delta chunk
    with the same index are always captured.
    """

    def __init__(
        self,
        store: ThoughtSignatureStore,
        *,
        id_transform: Callable[[str], str | None] | None = None,
        max_frame_bytes: int = 16 * 1024 * 1024,
    ) -> None:
        self._store = store
        self._id_transform = id_transform
        self._parser = SseParser(max_frame_bytes=max_frame_bytes)
        self._done = False
        self._index_to_id: dict[tuple[int, int], str] = {}
        self._index_to_pending_sig: dict[tuple[int, int], str] = {}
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
        for choice_pos, choice in enumerate(choices):
            if not isinstance(choice, dict):
                continue
            choice_idx = choice.get("index")
            choice_idx = choice_idx if type(choice_idx) is int else choice_pos
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue
            tool_calls = delta.get("tool_calls")
            if not isinstance(tool_calls, list):
                continue
            for pos, tc in enumerate(tool_calls):
                if not isinstance(tc, dict):
                    continue
                raw_idx = tc.get("index")
                idx = (choice_idx, raw_idx if type(raw_idx) is int else pos)
                call_id = _clean_str(tc.get("id"))
                if call_id:
                    self._index_to_id[idx] = call_id
                    pending_sig = self._index_to_pending_sig.pop(idx, None)
                    if pending_sig:
                        self.captured += _record_with_optional_transform(
                            self._store, call_id, pending_sig, self._id_transform
                        )
                sig = extract_thought_signature(tc)
                if sig:
                    known_id = call_id or self._index_to_id.get(idx)
                    if known_id:
                        self.captured += _record_with_optional_transform(
                            self._store, known_id, sig, self._id_transform
                        )
                    else:
                        self._index_to_pending_sig[idx] = sig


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


def inject_chat_request(
    body: Any,
    model_id: Any = None,
    *,
    request_model: Any = None,
    store: ThoughtSignatureStore,
) -> int:
    """Restore signatures (or the protocol fallback) before normalizing Antigravity tool IDs."""
    if not isinstance(body, dict):
        return 0
    messages = body.get("messages")
    if not isinstance(messages, list):
        return 0
    target_model = model_id if model_id is not None else body.get("model")
    if not is_antigravity_model(target_model, request_model):
        return 0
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
            call_id = tc.get("id")
            if not isinstance(call_id, str) or not call_id.strip():
                continue
            sig = store.get(call_id)
            extra = tc.get("extra_content")
            if not isinstance(extra, dict):
                extra = {}
                tc["extra_content"] = extra
            google = extra.get("google")
            if not isinstance(google, dict):
                google = {}
                extra["google"] = google
            google["thought_signature"] = sig or SENTINEL_SIGNATURE
            injected += int(sig is not None)
    normalize_antigravity_chat_tool_ids(body)
    return injected


_DEFAULT_LOCK = threading.Lock()
_DEFAULT_STORES: dict[Path, ThoughtSignatureStore] = {}
_ATEXIT_REGISTERED = False


def _default_path() -> Path:
    explicit = _clean_str(os.environ.get("UCP_THOUGHT_SIGNATURES"))
    if explicit:
        return Path(explicit)
    data_dir = _clean_str(os.environ.get("UNICLAUDE_DATA_DIR")) or "/data"
    return Path(data_dir) / "thought_signatures.json"


def _stop_default_stores() -> None:
    with _DEFAULT_LOCK:
        stores = list(_DEFAULT_STORES.values())
    for st in stores:
        try:
            st.stop_background(timeout=2.0)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Thought signature cache shutdown failed: %s", type(exc).__name__)


def get_default_store(path: str | Path | None = None, *, start_bg: bool = False) -> ThoughtSignatureStore:
    """Return a process-wide singleton store for ``path`` (defaults to ``$UNICLAUDE_DATA_DIR/thought_signatures.json``)."""
    global _ATEXIT_REGISTERED
    target = (Path(path) if path is not None else _default_path()).resolve()
    with _DEFAULT_LOCK:
        store = _DEFAULT_STORES.get(target)
        if store is None:
            store = ThoughtSignatureStore(target)
            _DEFAULT_STORES[target] = store
        if start_bg and not store._background:
            store.start_background()
            if not _ATEXIT_REGISTERED:
                atexit.register(_stop_default_stores)
                _ATEXIT_REGISTERED = True
        return store


def reset_default_stores() -> None:
    """Stop and clear process-wide default stores (for isolated tests)."""
    with _DEFAULT_LOCK:
        stores = list(_DEFAULT_STORES.values())
        _DEFAULT_STORES.clear()
    for st in stores:
        try:
            st.stop_background(timeout=2.0)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Thought signature cache shutdown failed: %s", type(exc).__name__)
