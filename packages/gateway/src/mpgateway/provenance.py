"""Persisted thinking provenance and server fallback markers.

Thinking origin: native Claude, AI Studio and Vertex reject history carrying signed
``thinking``/``redacted_thinking`` blocks issued by another upstream. Digests of the
blocks each source issued are remembered under the data directory, and before a
request goes to that source foreign blocks are removed (``redacted_thinking``) or
unsigned (``thinking`` signatures for AI Studio/Vertex). ``thinking`` blocks are
never removed for native Claude. Assistant text that opens with an unframed reasoning
label (another model's leaked thoughts) is replaced, for every candidate, unless it is
the trailing assistant message.

Fallback markers: when native Claude continues an answer on its fallback model it
inserts ``fallback`` content blocks that the client drops on the next turn; the server
then rejects the modified latest answer. Answers carrying markers are remembered by the
digest of their thinking signatures and the markers are restored before a request goes
to native Claude.

Only digests, block types, model names and timestamps are stored, never content.
"""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .state import CoalescingJsonWriter, read_json_document

THINKING_VERSION = "thinking-origin-v1"
MARKERS_VERSION = "fallback-markers-v1"
REDACTED = "redacted_thinking"
GEMINI_SIGNATURE_MARK = b"\x01i\x14}"
GEMINI_SIGNATURE_WINDOW = 64
_B64_HEAD = 4 * -(-GEMINI_SIGNATURE_WINDOW // 3)
UNFRAMED_LABELS = frozenset({"thought", "Thinking Process:", "\u601d\u7ef4\u94fe"})
UNFRAMED_PREFIX = "<thought"
# Sent upstream verbatim: the exact legacy text keeps prompt-cache prefixes stable.
PLACEHOLDER = "[\u5df2\u7701\u7565\uff1a\u8be5\u8f6e\u56de\u7b54\u6df7\u5165\u4e86\u53e6\u4e00\u6a21\u578b\u672a\u6807\u8bb0\u7684\u63a8\u7406\u8fc7\u7a0b]"
REMOVED_KINDS = ("redacted", "unframed_text")
KINDS = (*REMOVED_KINDS, "placeholder", "gemini_thinking_kept")


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def redacted_digest(block: Any) -> str | None:
    """Digest of a ``redacted_thinking`` block's data, or ``None``."""
    if not isinstance(block, Mapping) or block.get("type") != REDACTED:
        return None
    data = block.get("data")
    return _sha(data) if isinstance(data, str) and data else None


def signature_digest(block: Any) -> str | None:
    """Digest of a signed ``thinking`` signature or ``redacted_thinking`` data."""
    if not isinstance(block, Mapping):
        return None
    kind = block.get("type")
    raw = block.get("data") if kind == REDACTED else block.get("signature") if kind == "thinking" else None
    return _sha(raw) if isinstance(raw, str) and raw else None


def _content(message: Any) -> list[Any]:
    content = message.get("content") if isinstance(message, Mapping) else None
    return content if isinstance(content, list) else []


def is_gemini_signature(signature: Any) -> bool:
    """True when a ``thinking.signature`` decodes to a Gemini thought signature."""
    if not isinstance(signature, str) or not signature.strip():
        return False
    sig = signature.strip()
    head = sig[:_B64_HEAD]
    if len(sig) <= _B64_HEAD:
        head += "=" * (-len(head) % 4)
    decode = base64.urlsafe_b64decode if ("-" in head or "_" in head) else base64.b64decode
    try:
        raw = decode(head)
    except (binascii.Error, ValueError):
        return False
    return GEMINI_SIGNATURE_MARK in raw[:GEMINI_SIGNATURE_WINDOW]


def is_unframed_thought(text: Any) -> bool:
    """True when text opens with a reasoning label line and continues after it."""
    if not isinstance(text, str):
        return False
    lines = text.split("\n")
    for index, line in enumerate(lines):
        head = line.strip()
        if not head:
            continue
        if head in UNFRAMED_LABELS or head.startswith(UNFRAMED_PREFIX):
            return bool("\n".join(lines[index + 1:]).strip())
        return False
    return False


def _placeholder(cache_control: Any = None) -> dict[str, Any]:
    block: dict[str, Any] = {"type": "text", "text": PLACEHOLDER}
    if isinstance(cache_control, Mapping):
        block["cache_control"] = dict(cache_control)
    return block


def _sanitize(body: Any, rules: set[str], known: frozenset[str] = frozenset(), count_gemini: bool = False
              ) -> tuple[Any, dict[str, int]]:
    counts = dict.fromkeys(KINDS, 0)
    messages = body.get("messages") if isinstance(body, Mapping) else None
    if not isinstance(messages, list):
        return body, counts
    last = len(messages) - 1
    out: list[Any] = []
    changed = False
    for index, message in enumerate(messages):
        if not isinstance(message, Mapping) or str(message.get("role", "")).lower() != "assistant":
            out.append(message)
            continue
        trailing = index == last
        content = message.get("content")
        if isinstance(content, str):
            if "text" in rules and not trailing and is_unframed_thought(content):
                counts["unframed_text"] += 1
                counts["placeholder"] += 1
                out.append({**message, "content": [_placeholder()]})
                changed = True
            else:
                out.append(message)
            continue
        if not isinstance(content, list):
            out.append(message)
            continue
        kept: list[Any] = []
        dropped_text = False
        carry = None
        for block in content:
            kind = None
            if isinstance(block, Mapping):
                if block.get("type") == REDACTED and "redacted" in rules and redacted_digest(block) not in known:
                    kind = "redacted"
                elif (block.get("type") == "text" and "text" in rules and not trailing
                      and is_unframed_thought(block.get("text"))):
                    kind = "unframed_text"
            if kind is None:
                kept.append(block)
                if (count_gemini and isinstance(block, Mapping) and block.get("type") == "thinking"
                        and is_gemini_signature(block.get("signature"))):
                    counts["gemini_thinking_kept"] += 1
                continue
            counts[kind] += 1
            if kind == "unframed_text":
                dropped_text = True
                carry = block.get("cache_control") or carry
        if len(kept) == len(content):
            out.append(message)
            continue
        changed = True
        if kept:
            out.append({**message, "content": kept})
        elif dropped_text:
            counts["placeholder"] += 1
            out.append({**message, "content": [_placeholder(carry)]})
    if not changed:
        return body, counts
    return {**body, "messages": out}, counts


def without_foreign_signatures(body: Any, known: frozenset[str]) -> tuple[Any, int]:
    """Remove foreign ``redacted_thinking`` and blank foreign ``thinking`` signatures (AI Studio / Vertex)."""
    messages = body.get("messages") if isinstance(body, Mapping) else None
    if not isinstance(messages, list):
        return body, 0
    out: list[Any] = []
    removed = 0
    for message in messages:
        content = message.get("content") if isinstance(message, Mapping) else None
        if not isinstance(content, list) or str(message.get("role", "")).lower() != "assistant":
            out.append(message)
            continue
        kept: list[Any] = []
        changed = False
        for block in content:
            if isinstance(block, Mapping) and block.get("type") == REDACTED and signature_digest(block) not in known:
                removed += 1
                changed = True
                continue
            if (isinstance(block, Mapping) and block.get("type") == "thinking" and block.get("signature")
                    and signature_digest(block) not in known):
                removed += 1
                changed = True
                kept.append({**block, "signature": ""})
                continue
            kept.append(block)
        if not changed:
            out.append(message)
        elif kept:
            out.append({**message, "content": kept})
    return ({**body, "messages": out}, removed) if removed else (body, 0)


def _load_map(raw: Any) -> dict[str, float]:
    if not isinstance(raw, Mapping):
        return {}
    return {k: float(v) for k, v in raw.items()
            if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool)}


class ThinkingOrigin:
    """Digests of blocks issued by native Claude, AI Studio and Vertex, persisted as one document."""

    def __init__(self, path: Path | str | None = None, *, max_entries: int = 65536,
                 max_age_s: float = 180 * 86400, clock: Any = time.time) -> None:
        self._lock = threading.Lock()
        self._max_entries = max_entries
        self._max_age_s = max_age_s
        self._clock = clock
        self._maps: dict[str, dict[str, float]] = {"entries": {}, "aistudio_entries": {}, "vertex_entries": {}}
        self.counts = {
            "recorded": 0, "removed": 0, "aistudio_recorded": 0, "aistudio_removed": 0,
            "vertex_recorded": 0, "vertex_removed": 0, **{f"removed_{k}": 0 for k in REMOVED_KINDS},
            "placeholders": 0, "passed_gemini_thinking": 0, "other_removed_unframed_text": 0,
            "other_placeholders": 0,
        }
        self._writer = CoalescingJsonWriter(path, self._payload, name="thinking-origin")
        doc, self.error = read_json_document(self._writer.path)
        if isinstance(doc, Mapping):
            for name in self._maps:
                self._maps[name] = _load_map(doc.get(name))

    @property
    def writer(self) -> CoalescingJsonWriter:
        return self._writer

    def _payload(self) -> dict[str, Any]:
        with self._lock:
            payload: dict[str, Any] = {"version": THINKING_VERSION, "entries": dict(self._maps["entries"])}
            for name in ("aistudio_entries", "vertex_entries"):
                if self._maps[name]:
                    payload[name] = dict(self._maps[name])
            return payload

    def _prune_locked(self, now: float) -> None:
        for name, mapping in self._maps.items():
            fresh = {k: at for k, at in mapping.items() if now - at <= self._max_age_s}
            if len(fresh) > self._max_entries:
                keep = sorted(fresh, key=fresh.__getitem__)[-self._max_entries:]
                fresh = {k: fresh[k] for k in keep}
            self._maps[name] = fresh

    def _remember(self, name: str, keys: list[str], counter: str) -> int:
        if not keys:
            return 0
        now = self._clock()
        with self._lock:
            for key in keys:
                self._maps[name][key] = now
            self._prune_locked(now)
            self.counts[counter] += len(keys)
        self._writer.changed()
        return len(keys)

    def remember(self, message: Any, *, channel: str, native_claude: bool) -> int:
        """Record the issued blocks of an answer from native Claude, AI Studio or Vertex."""
        if native_claude:
            keys = [k for k in (redacted_digest(b) for b in _content(message)) if k]
            return self._remember("entries", keys, "recorded")
        keys = [k for k in (signature_digest(b) for b in _content(message)) if k]
        if channel == "aistudio":
            return self._remember("aistudio_entries", keys, "aistudio_recorded")
        if channel == "vertex-api":
            return self._remember("vertex_entries", keys, "vertex_recorded")
        return 0

    def for_native_claude(self, body: Any) -> tuple[Any, dict[str, int]]:
        """Drop foreign ``redacted_thinking`` and unframed-thought text before native Claude."""
        with self._lock:
            known = frozenset(self._maps["entries"])
        out, counts = _sanitize(body, {"redacted", "text"}, known, count_gemini=True)
        with self._lock:
            removed = sum(counts[k] for k in REMOVED_KINDS)
            self.counts["removed"] += removed
            for kind in REMOVED_KINDS:
                self.counts[f"removed_{kind}"] += counts[kind]
            self.counts["placeholders"] += counts["placeholder"]
            self.counts["passed_gemini_thinking"] += counts["gemini_thinking_kept"]
        return out, counts

    def without_unframed(self, body: Any) -> tuple[Any, int]:
        """Replace unframed-thought text (any candidate other than native Claude)."""
        out, counts = _sanitize(body, {"text"})
        if counts["unframed_text"]:
            with self._lock:
                self.counts["other_removed_unframed_text"] += counts["unframed_text"]
                self.counts["other_placeholders"] += counts["placeholder"]
        return out, counts["unframed_text"]

    def for_signed_source(self, body: Any, channel: str) -> tuple[Any, int]:
        """Strip foreign signatures before AI Studio (``aistudio``) or Vertex (``vertex-api``)."""
        name = {"aistudio": "aistudio_entries", "vertex-api": "vertex_entries"}.get(channel)
        if name is None:
            return body, 0
        with self._lock:
            known = frozenset(self._maps[name])
        out, removed = without_foreign_signatures(body, known)
        if removed:
            with self._lock:
                self.counts[f"{name.split('_')[0]}_removed"] += removed
        return out, removed

    def status(self) -> dict[str, Any]:
        """Entry counts and cleanup counters (no content)."""
        with self._lock:
            return {
                "version": THINKING_VERSION, "entries": len(self._maps["entries"]),
                "aistudio_entries": len(self._maps["aistudio_entries"]),
                "vertex_entries": len(self._maps["vertex_entries"]), **self.counts, "error": self.error,
            }


def _is_marker(block: Any) -> bool:
    return isinstance(block, Mapping) and block.get("type") == "fallback"


def canonical_marker(block: Any) -> dict[str, Any] | None:
    """The input form of a fallback marker (the two model names), else ``None``."""
    if not _is_marker(block):
        return None

    def model(side: Any) -> str | None:
        value = side.get("model") if isinstance(side, Mapping) else None
        return value if isinstance(value, str) and 0 < len(value) <= 256 else None

    source, target = model(block.get("from")), model(block.get("to"))
    if source is None or target is None:
        return None
    return {"type": "fallback", "from": {"model": source}, "to": {"model": target}}


def marker_key(blocks: list[Any]) -> str | None:
    """Digest of the thinking signatures in order (markers ignored); ``None`` without any."""
    parts: list[str] = []
    for block in blocks:
        if not isinstance(block, Mapping) or _is_marker(block):
            continue
        if block.get("type") == "thinking":
            value = block.get("signature")
        elif block.get("type") == REDACTED:
            value = block.get("data")
        else:
            continue
        if not isinstance(value, str) or not value:
            return None
        parts.append(value)
    return _sha("\x1f".join(parts)) if parts else None


def _skeleton(blocks: list[Any]) -> list[Any]:
    return [b.get("type") if isinstance(b, Mapping) else None for b in blocks if not _is_marker(b)]


class FallbackMarkers:
    """Remember answers carrying ``fallback`` blocks and restore the blocks for native Claude."""

    def __init__(self, path: Path | str | None = None, *, max_entries: int = 4096,
                 max_age_s: float = 30 * 86400, clock: Any = time.time) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._max_entries = max_entries
        self._max_age_s = max_age_s
        self._clock = clock
        self.counts = {"recorded": 0, "restored": 0}
        self._writer = CoalescingJsonWriter(path, self._payload, name="fallback-markers")
        doc, self.error = read_json_document(self._writer.path)
        if isinstance(doc, Mapping) and isinstance(doc.get("entries"), Mapping):
            self._entries = {k: dict(v) for k, v in doc["entries"].items() if isinstance(k, str) and isinstance(v, Mapping)}

    @property
    def writer(self) -> CoalescingJsonWriter:
        return self._writer

    def _payload(self) -> dict[str, Any]:
        with self._lock:
            return {"version": MARKERS_VERSION, "entries": copy.deepcopy(self._entries)}

    def remember(self, message: Any) -> int:
        """Record an answer that carries markers; returns the number of markers."""
        content = _content(message)
        markers = [[i, canonical_marker(b)] for i, b in enumerate(content) if _is_marker(b)]
        if not markers or any(block is None for _, block in markers):
            return 0
        key = marker_key(content)
        if key is None:
            return 0
        now = self._clock()
        with self._lock:
            self._entries[key] = {"skeleton": _skeleton(content), "markers": markers, "at": now}
            fresh = {k: v for k, v in self._entries.items() if now - float(v.get("at") or 0) <= self._max_age_s}
            if len(fresh) > self._max_entries:
                keep = sorted(fresh, key=lambda k: float(fresh[k].get("at") or 0))[-self._max_entries:]
                fresh = {k: fresh[k] for k in keep}
            self._entries = fresh
            self.counts["recorded"] += 1
        self._writer.changed()
        return len(markers)

    def restore(self, body: Any) -> tuple[Any, int]:
        """Return the body with markers put back into remembered answers, and how many were added."""
        messages = body.get("messages") if isinstance(body, Mapping) else None
        if not isinstance(messages, list):
            return body, 0
        fixed: dict[int, list[Any]] = {}
        with self._lock:
            if not self._entries:
                return body, 0
            for index, message in enumerate(messages):
                if not isinstance(message, Mapping) or message.get("role") != "assistant":
                    continue
                content = message.get("content")
                if not isinstance(content, list) or any(_is_marker(b) for b in content):
                    continue
                entry = self._entries.get(marker_key(content) or "")
                if not entry or _skeleton(content) != entry.get("skeleton"):
                    continue
                out = list(content)
                valid = True
                for position, block in sorted(entry.get("markers") or [], key=lambda item: item[0]):
                    if not isinstance(position, int) or position < 0 or position > len(out):
                        valid = False
                        break
                    out.insert(position, copy.deepcopy(block))
                if valid:
                    fixed[index] = out
            if not fixed:
                return body, 0
            self.counts["restored"] += len(fixed)
        new_messages = [{**m, "content": fixed[i]} if i in fixed else m for i, m in enumerate(messages)]
        added = sum(len(c) - len(messages[i]["content"]) for i, c in fixed.items())
        return {**body, "messages": new_messages}, added

    def status(self) -> dict[str, Any]:
        """Entry and restore counters (no content)."""
        with self._lock:
            return {"version": MARKERS_VERSION, "entries": len(self._entries), **self.counts, "error": self.error}
