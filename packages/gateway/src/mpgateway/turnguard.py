"""Answer-side guards: fabricated conversation turns and post-text thinking in live streams.

Some models continue past their answer and write a fake next turn (``user<system-reminder>``,
``[Request interrupted by user]`` ...). Text from the first such marker on is cut, both in
aggregated answers and incrementally in live streams. A marker counts only at the start of a
line that follows a blank line (or at offset 0 for a bare harness tag), outside code fences;
markers that need the next line or the rest of the line as confirmation wait for it.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from typing import Any

_ROLES = ("user", "assistant", "system")
_TAGS: tuple[tuple[str, str | None, str | None], ...] = (
    ("<task-notification>", None, "<task-id>"),
    ("[SYSTEM NOTIFICATION", " - NOT USER INPUT]", None),
    ("[Request interrupted", " by user]", None),
    (" The task tools haven't been used", " recently", None),
    ("<system-reminder>", None, None),
    ("<local-command-", None, None),
    ("<command-name>", None, None),
)
MARKERS = tuple((role + tag, same, nxt) for role in _ROLES for tag, same, nxt in _TAGS)
BARE_MARKERS = tuple((tag, same, nxt) for tag, same, nxt in _TAGS if not tag.startswith(" "))
_FENCES = ("```", "~~~")
_BARE_ROLE = "user"
THINKING_TYPES = frozenset({"thinking", "redacted_thinking"})


def _bare_role_hit(line: str) -> bool:
    if not line.startswith(_BARE_ROLE):
        return False
    rest = line[len(_BARE_ROLE):]
    return rest[:1] not in ("<", "[") and bool(rest.strip())


def _match_marker(line: str, *, at_zero: bool, armed: bool) -> tuple[str, str | None, str | None] | None:
    if at_zero:
        for marker, same, nxt in BARE_MARKERS:
            if line.startswith(marker):
                return marker, same, nxt
    if armed:
        for marker, same, nxt in MARKERS:
            if line.startswith(marker):
                return marker, same, nxt
        if _bare_role_hit(line):
            return _BARE_ROLE, None, None
    return None


def _confirms(line: str, next_line: str | None, marker: str, same: str | None, nxt: str | None) -> bool:
    if same is not None:
        return line[len(marker):].startswith(same)
    if nxt is not None:
        return (next_line or "").startswith(nxt)
    return True


def find_fabricated_turn(text: Any) -> int | None:
    """Offset where a fabricated turn starts (including its leading blank lines), else ``None``."""
    if not isinstance(text, str) or not text:
        return None
    lines = text.split("\n")
    pos = 0
    fence = False
    for index, line in enumerate(lines):
        stripped = line.lstrip(" ")
        if len(line) - len(stripped) < 4 and stripped.startswith(_FENCES):
            fence = not fence
            pos += len(line) + 1
            continue
        if not fence:
            armed = index == 0 or lines[index - 1].strip() == ""
            hit = _match_marker(line, at_zero=pos == 0, armed=armed)
            if hit is not None:
                marker, same, nxt = hit
                following = lines[index + 1] if index + 1 < len(lines) else ""
                if _confirms(line, following, marker, same, nxt):
                    back = pos
                    cursor = index - 1
                    while cursor >= 0 and lines[cursor].strip() == "":
                        back -= len(lines[cursor]) + 1
                        cursor -= 1
                    return back
        pos += len(line) + 1
    return None


class FabricatedTurnGate:
    """Incremental equivalent of ``find_fabricated_turn``: ``join(feed(chunks)) + flush()`` equals ``text[:cut]``."""

    def __init__(self) -> None:
        self._pend = ""
        self._blanks: list[str] = []
        self._fence = False
        self._armed = True
        self._line_open = False
        self._pos = 0
        self._held_line = ""
        self._held_hit: tuple[str, str | None, str | None] | None = None
        self.tripped = False
        self.cut_at: int | None = None
        self.marker = ""

    def _ambiguous(self, part: str) -> bool:
        if not part:
            return True
        for fence in _FENCES:
            if fence.startswith(part) or part.startswith(fence):
                return True
        candidates: tuple[tuple[str, str | None, str | None], ...] = ()
        if self._armed:
            candidates += MARKERS
        if self._pos == 0:
            candidates += BARE_MARKERS
        for marker, same, _ in candidates:
            if marker.startswith(part):
                return True
            if same is not None and part.startswith(marker) and same.startswith(part[len(marker):]):
                return True
        if self._armed:
            if _BARE_ROLE.startswith(part):
                return True
            if part.startswith(_BARE_ROLE) and part[len(_BARE_ROLE):][:1] in ("<", "["):
                return True
        return False

    def _trip(self, at: int, marker: str) -> None:
        self.tripped = True
        self.cut_at = at - sum(len(b) for b in self._blanks)
        self._blanks.clear()
        self.marker = marker

    def _release_held(self) -> str:
        held = self._held_line
        self._held_line = ""
        self._held_hit = None
        self._pos += len(held)
        self._armed = held[:-1].strip() == "" if held.endswith("\n") else False
        blanks = "".join(self._blanks)
        self._blanks.clear()
        return blanks + held

    def _take_line(self, line: str, next_known: str | None) -> tuple[str, bool]:
        stripped = line.lstrip(" ")
        if len(line) - len(stripped) < 4 and stripped.startswith(_FENCES):
            self._fence = not self._fence
            self._pos += len(line) + 1
            self._armed = False
            blanks = "".join(self._blanks)
            self._blanks.clear()
            return blanks + line + "\n", False
        if not self._fence:
            hit = _match_marker(line, at_zero=self._pos == 0, armed=self._armed)
            if hit is not None:
                marker, same, nxt = hit
                if nxt is not None and next_known is None:
                    self._held_line = line + "\n"
                    self._held_hit = hit
                    return "", True
                if _confirms(line, next_known or "", marker, same, nxt):
                    self._trip(self._pos, marker)
                    return "", False
        self._pos += len(line) + 1
        if line.strip() == "":
            self._armed = True
            self._blanks.append(line + "\n")
            return "", False
        self._armed = False
        held = "".join(self._blanks)
        self._blanks.clear()
        return held + line + "\n", False

    def feed(self, text: str) -> str:
        """Return the part of ``text`` that is safe to emit now."""
        if self.tripped or not text:
            return ""
        out: list[str] = []
        buf = self._pend + text
        self._pend = ""
        while buf:
            newline = buf.find("\n")
            if self._held_hit is not None:
                marker, same, nxt = self._held_hit
                if nxt is not None and buf.startswith(nxt):
                    self._trip(self._pos, marker)
                    self._held_line, self._held_hit = "", None
                    return "".join(out)
                if newline < 0:
                    if nxt is not None and buf and not nxt.startswith(buf):
                        out.append(self._release_held())
                        continue
                    self._pend = buf
                    return "".join(out)
                if _confirms(self._held_line[:-1], buf[:newline], marker, same, nxt):
                    self._trip(self._pos, marker)
                    self._held_line, self._held_hit = "", None
                    return "".join(out)
                out.append(self._release_held())
                continue
            if newline < 0:
                if self._line_open:
                    out.append(buf)
                    self._pos += len(buf)
                    return "".join(out)
                if not self._fence:
                    hit = _match_marker(buf, at_zero=self._pos == 0, armed=self._armed)
                    if hit is not None:
                        marker, same, nxt = hit
                        if (same is not None and buf[len(marker):].startswith(same)) or (
                                same is None and nxt is None and marker == _BARE_ROLE):
                            self._trip(self._pos, marker)
                            return "".join(out)
                if self._ambiguous(buf):
                    self._pend = buf
                else:
                    out.append("".join(self._blanks))
                    self._blanks.clear()
                    out.append(buf)
                    self._pos += len(buf)
                    self._line_open = True
                    self._armed = False
                return "".join(out)
            line, rest = buf[:newline], buf[newline + 1:]
            if self._line_open:
                out.append(line + "\n")
                self._pos += len(line) + 1
                self._line_open = False
                self._armed = False
                buf = rest
                continue
            next_known = rest.split("\n", 1)[0] if "\n" in rest else None
            emitted, need_next = self._take_line(line, next_known)
            out.append(emitted)
            if self.tripped:
                return "".join(out)
            buf = rest
            if need_next and not buf:
                return "".join(out)
        return "".join(out)

    def flush(self) -> str:
        """Stream ended: release anything still held unless a pending marker is confirmed by end of text."""
        if self.tripped:
            return ""
        out = ""
        if self._held_hit is not None:
            marker, same, nxt = self._held_hit
            if nxt is None and _confirms(self._held_line[:-1], "", marker, same, nxt):
                self._trip(self._pos, marker)
                self._held_line, self._held_hit = "", None
                return ""
            out += self._release_held()
        blanks = "".join(self._blanks)
        self._blanks.clear()
        pend, self._pend = self._pend, ""
        self._pos += len(pend)
        return out + blanks + pend


def cut_info(marker: str, offset: int, removed: int, block_index: int, mode: str) -> dict[str, Any]:
    """Content-free description of a cut for logs."""
    return {"offset": offset, "removed_chars": removed, "marker": marker[:40].replace("\n", " "),
            "block_index": block_index, "mode": mode}


def strip_fabricated_turn(message: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Cut the first text block containing a fabricated turn and every block after it."""
    content = message.get("content")
    if not isinstance(content, list):
        return message, None
    for index, block in enumerate(content):
        if not isinstance(block, Mapping) or block.get("type") != "text":
            continue
        text = block.get("text")
        cut = find_fabricated_turn(text)
        if cut is None:
            continue
        head = text[:cut].rstrip("\n")
        kept: list[Any] = [dict(b) if isinstance(b, Mapping) else b for b in content[:index]]
        if head:
            kept.append({**block, "text": head})
        if not kept:
            kept = [{"type": "text", "text": ""}]
        has_tool = any(isinstance(b, Mapping) and b.get("type") == "tool_use" for b in kept)
        out = {**message, "content": kept, "stop_reason": "tool_use" if has_tool else "end_turn"}
        marker = text[cut:cut + 60].split("\n", 1)[0]
        return out, cut_info(marker, cut, len(text) - cut, index, "aggregate")
    return message, None


def strip_fabricated_turn_openai(obj: dict[str, Any], path: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Cut the first fabricated turn from an OpenAI Chat Completions or Responses JSON object."""
    if not isinstance(obj, Mapping):
        return obj, None
    if path == "/v1/responses":
        output = obj.get("output")
        if not isinstance(output, list):
            return obj, None
        for idx, item in enumerate(output):
            if not isinstance(item, Mapping) or item.get("type") != "message":
                continue
            content = item.get("content")
            if not isinstance(content, list):
                continue
            for c_idx, part in enumerate(content):
                if not isinstance(part, Mapping) or part.get("type") not in ("output_text", "text"):
                    continue
                text = part.get("text")
                cut = find_fabricated_turn(text)
                if cut is None:
                    continue
                head = text[:cut].rstrip("\n")
                new_parts = [dict(p) if isinstance(p, Mapping) else p for p in content[:c_idx]]
                new_parts.append({**part, "text": head})
                new_output = [dict(o) if isinstance(o, Mapping) else o for o in output[:idx]]
                new_output.append({**item, "content": new_parts})
                out = {**obj, "output": new_output, "status": "completed"}
                marker = text[cut:cut + 60].split("\n", 1)[0]
                return out, cut_info(marker, cut, len(text) - cut, idx, "aggregate")
        return obj, None
    choices = obj.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
        return obj, None
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, Mapping):
        return obj, None
    text = message.get("content")
    cut = find_fabricated_turn(text)
    if cut is None:
        return obj, None
    head = text[:cut].rstrip("\n")
    new_message = {**message, "content": head}
    new_choice = {**choice, "message": new_message, "finish_reason": "stop"}
    out = {**obj, "choices": [new_choice, *choices[1:]]}
    marker = text[cut:cut + 60].split("\n", 1)[0]
    return out, cut_info(marker, cut, len(text) - cut, 0, "aggregate")


def _sse(event: str, data: Mapping[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n".encode("utf-8")


class LiveEventFilter:
    """Rewrite a live Anthropic event stream: fabricated-turn cut, thinking-disabled coalescing,
    and dropping thinking emitted after text unless a tool call follows."""

    def __init__(self, *, guard: bool = True, single_turn_no_thinking: bool = False,
                 buffer_post_text_thinking: bool = True, subscription_review: bool = False) -> None:
        self.guard = guard
        self.single_turn = single_turn_no_thinking
        self.buffer_post_text_thinking = buffer_post_text_thinking
        self.subscription_review = subscription_review
        self.cut: dict[str, Any] | None = None
        self.finished = False
        self._gates: dict[int, FabricatedTurnGate] = {}
        self._index_map: dict[int, int] = {}
        self._next_index = 0
        self._suppressed: set[int] = set()
        self._buffered: dict[int, list[dict[str, Any]]] = {}
        self._buffered_order: list[int] = []
        self._coalesced_out: int | None = None
        self._coalesced_src: int | None = None
        self._seen_text = False
        self._seen_tool = False

    def _end(self) -> Iterator[bytes]:
        self.finished = True
        if self.subscription_review:
            return
        yield _sse("message_delta", {"type": "message_delta", "delta": {
            "stop_reason": "tool_use" if self._seen_tool else "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 0}})
        yield _sse("message_stop", {"type": "message_stop"})

    def _flush_buffered(self) -> Iterator[bytes]:
        for source in self._buffered_order:
            out_index = self._next_index
            self._next_index += 1
            for data in self._buffered.get(source) or ():
                yield _sse(str(data.get("type")), {**data, "index": out_index} if "index" in data else data)
        self._buffered.clear()
        self._buffered_order.clear()

    def _gate_text(self, out_index: int, text: str) -> Iterator[bytes]:
        gate = self._gates.get(out_index)
        if gate is None:
            if text:
                yield _sse("content_block_delta", {"type": "content_block_delta", "index": out_index,
                                                   "delta": {"type": "text_delta", "text": text}})
            return
        safe = gate.feed(text)
        if safe:
            yield _sse("content_block_delta", {"type": "content_block_delta", "index": out_index,
                                               "delta": {"type": "text_delta", "text": safe}})
        if gate.tripped:
            yield _sse("content_block_stop", {"type": "content_block_stop", "index": out_index})
            self.cut = cut_info(gate.marker, gate.cut_at or 0, 0, out_index, "live")
            yield from self._end()

    def feed(self, name: str, data: dict[str, Any], frame: bytes) -> Iterator[bytes]:
        """Frames to relay for one upstream event (empty once the stream was cut)."""
        if self.finished:
            return
        kind = data.get("type") or name
        index = data.get("index")
        if kind == "content_block_start" and type(index) is int:
            block = data.get("content_block") if isinstance(data.get("content_block"), Mapping) else {}
            btype = block.get("type")
            if self.single_turn and btype in THINKING_TYPES:
                self._suppressed.add(index)
                return
            if self.single_turn and btype == "text" and self._coalesced_out is not None:
                self._index_map[index] = self._coalesced_out
                self._coalesced_src = index
                yield from self._gate_text(self._coalesced_out, str(block.get("text") or ""))
                return
            if self.buffer_post_text_thinking and not self.single_turn and self._seen_text and btype in THINKING_TYPES:
                self._buffered[index] = [dict(data)]
                self._buffered_order.append(index)
                return
            if btype in ("tool_use", "server_tool_use", "mcp_tool_use"):
                self._seen_tool = True
                yield from self._flush_buffered()
            elif btype == "text":
                self._seen_text = True
                self._buffered.clear()
                self._buffered_order.clear()
            out_index = self._next_index
            self._next_index += 1
            self._index_map[index] = out_index
            if btype == "text":
                if self.single_turn:
                    self._coalesced_out, self._coalesced_src = out_index, index
                if self.guard:
                    self._gates[out_index] = FabricatedTurnGate()
                inline = str(block.get("text") or "")
                if inline and self.guard:
                    yield _sse("content_block_start", {**data, "index": out_index,
                                                       "content_block": {**block, "text": ""}})
                    yield from self._gate_text(out_index, inline)
                    return
            yield _sse("content_block_start", {**data, "index": out_index})
            return
        if kind == "content_block_delta" and type(index) is int:
            if index in self._suppressed:
                return
            if index in self._buffered:
                self._buffered[index].append(dict(data))
                return
            out_index = self._index_map.get(index, index)
            delta = data.get("delta") if isinstance(data.get("delta"), Mapping) else {}
            if delta.get("type") == "text_delta":
                yield from self._gate_text(out_index, str(delta.get("text") or ""))
                return
            yield _sse("content_block_delta", {**data, "index": out_index})
            return
        if kind == "content_block_stop" and type(index) is int:
            if index in self._suppressed:
                self._suppressed.discard(index)
                return
            if index in self._buffered:
                self._buffered[index].append(dict(data))
                return
            if self.single_turn and index == self._coalesced_src:
                return
            out_index = self._index_map.get(index, index)
            gate = self._gates.pop(out_index, None)
            if gate is not None:
                tail = gate.flush()
                if tail:
                    yield _sse("content_block_delta", {"type": "content_block_delta", "index": out_index,
                                                       "delta": {"type": "text_delta", "text": tail}})
            yield _sse("content_block_stop", {**data, "index": out_index})
            return
        if kind in ("message_delta", "message_stop"):
            if self.single_turn and self._coalesced_out is not None:
                yield _sse("content_block_stop", {"type": "content_block_stop", "index": self._coalesced_out})
                self._coalesced_out = None
                self._coalesced_src = None
            delta = data.get("delta") if isinstance(data.get("delta"), Mapping) else {}
            if kind == "message_delta" and delta.get("stop_reason") == "tool_use":
                yield from self._flush_buffered()
            else:
                self._buffered.clear()
                self._buffered_order.clear()
        yield frame
