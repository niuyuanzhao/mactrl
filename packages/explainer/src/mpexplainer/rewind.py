"""Going back to an earlier question of the explanation stream.

Trying a question again continues from just before it, so every later turn belongs to the version that was
left. A turn records the versions it was asked under as ``on_attempts`` (``{turn id: attempt id}``); it is part
of the stream only while each of those turns shows that version. Nothing is deleted: choosing the earlier
version again brings its later turns back.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .stream import attempts_of

_ANSWERED = frozenset({"done", "completed"})


def turn_id_of(record: Mapping[str, Any]) -> str:
    return str(record.get("turn_id") or record.get("event_id") or "")


def shown_attempt(record: Mapping[str, Any]) -> str:
    return str(record.get("active_attempt_id") or record.get("attempt_id") or "")


def _shown(records: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    return {turn_id_of(record): shown_attempt(record) for record in records}


def left_turns(records: Sequence[Mapping[str, Any]]) -> set[str]:
    """Return the turns that belong to a version no longer shown."""
    shown = _shown(records)
    return {
        turn_id_of(record) for record in records
        if any(shown.get(tid, attempt) != attempt for tid, attempt in (record.get("on_attempts") or {}).items())
    }


def later_turns(records: Sequence[Mapping[str, Any]], *, deleted: set[str]) -> dict[str, int]:
    """Count, per attempt id not shown, the turns that choosing it would bring back."""
    shown = _shown(records)
    counts: dict[str, int] = {}
    for record in records:
        if turn_id_of(record) in deleted:
            continue
        away = {a for tid, a in (record.get("on_attempts") or {}).items() if shown.get(tid, a) != a}
        if len(away) == 1:
            attempt = away.pop()
            counts[attempt] = counts.get(attempt, 0) + 1
    return counts


def versions_now(records: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Return what a new turn is asked under: the shown version of every turn that has more than one."""
    left = left_turns(records)
    return {
        turn_id_of(record): shown_attempt(record) for record in records
        if len(record.get("attempts") or []) > 1 and turn_id_of(record) not in left
    }


def go_back(records: Sequence[dict[str, Any]], record: dict[str, Any], attempt_id: str) -> None:
    """Show the new attempt of ``record``; the turns after it stay with the version shown until now."""
    tid, before = turn_id_of(record), shown_attempt(record)
    if not record.get("attempts"):
        record["attempts"] = attempts_of(record)
    after = False
    for other in records:
        if after:
            other.setdefault("on_attempts", {}).setdefault(tid, before)
        after = after or other is record
    record["active_attempt_id"] = attempt_id
    record["went_back_from"] = before


def settle(records: Sequence[dict[str, Any]], record: dict[str, Any], attempt_id: str, *, answered: bool) -> None:
    """Finish going back: an attempt without an answer returns the stream to the answer it had before."""
    before = record.pop("went_back_from", None)
    if before is None or answered:
        return
    had_answer = any(a.get("attempt_id") == before and a.get("status") in _ANSWERED for a in record.get("attempts") or [])
    lost, kept = (attempt_id, before) if had_answer else (before, attempt_id)
    record["active_attempt_id"] = kept
    tid = turn_id_of(record)
    for other in records:
        stamps = other.get("on_attempts") or {}
        if stamps.get(tid) == lost:
            stamps[tid] = kept
