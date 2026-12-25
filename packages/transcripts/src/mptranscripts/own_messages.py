"""Read the user's latest messages straight from a session file, without the index."""

from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
from typing import NamedTuple

from .rows import (
    _QUEUED_NEEDLE, _REPLY_NEEDLES, _decode_record, _instant, is_own_words, _project, _queued_prompt, _record_id,
    _reply_in_dialog, _sent_again,
)

_BLOCK_BYTES = 1024 * 1024
_ASSISTANT_NEEDLE = b'"assistant"'
# Every row that matters names one of these; the rest is not decoded.
_NEEDLES = (b'"compact_boundary"', b'"promptSource"', _QUEUED_NEEDLE, *_REPLY_NEEDLES)


class OwnMessage(NamedTuple):
    """One message the user wrote, with the time Claude Code recorded for it (ISO 8601, UTC).

    ``before`` is the assistant's last text ahead of it, which is what a short reply answers.
    """

    timestamp: str
    text: str
    before: str = ""


def _lines_from_end(path: Path | str, max_bytes: int) -> Iterator[bytes]:
    """Yield the lines within the last ``max_bytes``, last line first, one block in memory at a time.

    The first and the last line of that range may be cut; a cut row does not decode.
    """
    with open(path, "rb") as handle:
        end = handle.seek(0, os.SEEK_END)
        floor = max(0, end - max_bytes)
        cut: list[bytes] = []  # Pieces of the line that the block boundaries cut, last piece first.
        while end > floor:
            start = max(floor, end - _BLOCK_BYTES)
            handle.seek(start)
            lines = handle.read(end - start).split(b"\n")
            if len(lines) > 1:
                yield b"".join((lines[-1], *reversed(cut)))
                yield from reversed(lines[1:-1])
                cut = []
            cut.append(lines[0])
            end = start
        yield b"".join(reversed(cut))


def own_messages_since_compaction(
    path: Path | str, *, max_bytes: int = 256 * 1024 * 1024,
) -> tuple[OwnMessage, ...]:
    """Return what the user wrote in a session file since its last compaction, oldest first.

    The file is read from its end back to the last ``compact_boundary`` row, or to its start when it was never
    compacted. Authorship follows the rules of ``TranscriptStore.search_messages``, with prompts sent while
    Claude was working included and a queued prompt that was sent again returned once. In addition it includes
    comments on rejected calls and answers to question dialogs, which search does not cover. Rows that a fork copied
    from its parent session count: they belong to the conversation in this file.

    ``max_bytes`` bounds both memory and time. When it is reached first, the messages read so far are returned:
    the newest ones, without a sign that older ones are missing. Raises ``OSError`` for an unreadable file.
    """
    found: dict[str, tuple[float, OwnMessage]] = {}
    sent: dict[str, float] = {}
    waiting: list[str] = []  # Messages whose preceding assistant text has not been met yet, walking backwards.
    for line in _lines_from_end(path, max_bytes):
        answers = bool(waiting) and _ASSISTANT_NEEDLE in line
        if not (answers or any(needle in line for needle in _NEEDLES)) or (record := _decode_record(line)) is None:
            continue
        if record.get("type") == "assistant":
            turn_id = _record_id(record)
            turn = _project(record, record.get("sessionId", record.get("session_id")), turn_id) if turn_id else None
            if turn is not None:
                for uid in waiting:
                    found[uid] = (found[uid][0], found[uid][1]._replace(before=turn.text))
                waiting.clear()
            continue
        if record.get("type") == "system" and record.get("subtype") == "compact_boundary" and not record.get("isSidechain"):
            break
        turn_id, when = _record_id(record), _instant(record.get("timestamp"))
        if turn_id is None or when is None:
            continue
        if (reply := _reply_in_dialog(record)) is not None:
            found[turn_id] = (when, OwnMessage(record["timestamp"], reply))
            waiting.append(turn_id)
            continue
        session_id = record.get("sessionId", record.get("session_id"))
        prompt = _queued_prompt(record, session_id, turn_id)
        turn = prompt or (_project(record, session_id, turn_id) if is_own_words(record) else None)
        if turn is not None and not _sent_again(sent, turn.text, when, queued=prompt is not None):
            found[turn_id] = (when, OwnMessage(record["timestamp"], turn.text))
            waiting.append(turn_id)
    return tuple(message for _when, message in sorted(reversed(found.values()), key=lambda item: item[0]))
