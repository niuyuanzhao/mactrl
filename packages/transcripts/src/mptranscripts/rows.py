"""What one transcript row says: its turn, its time, and whether the user wrote it.

Only the standard library is imported here, so that a hook process can apply these rules cheaply.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
from typing import Any

_ALLOWED_ORIGIN_KINDS = frozenset({"human"})
_DENIED_ORIGIN_KINDS = frozenset({
    "task-notification",
    "task_notification",
    "cron",
    "session_cron",
    "hook",
    "system",
    "subagent",
    "agent",
    "workflow",
    "monitor",
    "notification",
    "background",
    "internal",
    "mcp",
})
_MACHINE_FLAGS = (
    "isMeta", "isSidechain", "isSynthetic", "toolUseResult", "isCompactSummary", "isVisibleInTranscriptOnly",
)
_OWN_PROMPT_SOURCES = ("typed", "queued", "suggestion_accepted")  # an accepted suggestion is a message the user sent
_QUEUED_NEEDLE = b'"queued_command"'
# An interrupt hands a queued prompt back, and it is usually sent again as an ordinary row within a minute.
_RESEND_S = 300.0


@dataclass(frozen=True, slots=True)
class TranscriptTurn:
    session_id: str
    turn_id: str
    role: str
    text: str
    verified: bool = False


def _decode_record(line: bytes) -> dict[str, Any] | None:
    try:
        record = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def _record_id(record: dict[str, Any]) -> str | None:
    turn_id = record.get("uuid", record.get("turn_id"))
    if not isinstance(turn_id, str) or not turn_id.strip():
        return None
    try:
        turn_id.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return turn_id


def _project(record: dict[str, Any], session_id: str, turn_id: str) -> TranscriptTurn | None:
    claimed_session = record.get("sessionId", record.get("session_id"))
    if claimed_session is not None and claimed_session != session_id:
        return None
    role = record.get("type", record.get("role"))
    if role not in ("user", "assistant"):
        return None
    if role == "assistant" and record.get("isSidechain"):
        return None
    message = record.get("message", {})
    if not isinstance(message, dict) or message.get("role", role) != role:
        return None
    content = message.get("content", record.get("text"))
    plain_text = isinstance(content, str)
    if isinstance(content, list):
        texts = [
            block["text"] for block in content
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        ]
        plain_text = len(texts) == len(content)
        content = "\n".join(texts)
    if not isinstance(content, str) or not content.strip():
        return None
    verified = (
        claimed_session == session_id and role == "user" and plain_text
        and not any(record.get(flag) for flag in _MACHINE_FLAGS)
    )
    # SQLite strings require valid UTF-8, including JSON-escaped code points.
    try:
        content.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return TranscriptTurn(session_id, turn_id, role, content, verified)


def _origin_is_human(origin: Any) -> bool:
    """Validate an entry's origin field under HUMAN_INTERACTIVE_POLICY (fail-closed)."""
    if isinstance(origin, str):
        kind = origin.strip()
        return bool(kind) and kind not in _DENIED_ORIGIN_KINDS and kind in _ALLOWED_ORIGIN_KINDS
    if isinstance(origin, dict):
        raw_kind = origin.get("kind") if "kind" in origin else origin.get("type")
        if not isinstance(raw_kind, str) or isinstance(raw_kind, bool):
            return False
        kind = raw_kind.strip()
        return bool(kind) and kind not in _DENIED_ORIGIN_KINDS and kind in _ALLOWED_ORIGIN_KINDS
    return False


def is_own_words(record: dict[str, Any]) -> bool:
    """Report whether the user sent this row, judged only by what Claude Code recorded about the prompt.

    A row without ``promptSource`` is never attributed to the user: besides those prompts, the user
    role also carries command wrappers, interruption notices, injected templates and compaction summaries, and
    these lack the field. Missing an old message is cheaper than quoting a machine as the user.
    """
    origin = record.get("origin")
    return (
        record.get("promptSource") in _OWN_PROMPT_SOURCES
        and (origin is None or _origin_is_human(origin))
        and not any(record.get(flag) for flag in _MACHINE_FLAGS)
    )


def _queued_prompt(record: dict[str, Any], session_id: str, turn_id: str) -> TranscriptTurn | None:
    """Project a prompt the user sent while Claude was working, or None for any other row.

    Claude Code stores such a prompt as a ``queued_command`` attachment, not as a user row. Task notifications,
    messages from other sessions and scheduled prompts are queued the same way, so the row itself must state
    both that it is a prompt and that a human wrote it.
    """
    attachment = record.get("attachment")
    if (
        record.get("type") != "attachment" or not isinstance(attachment, dict)
        or attachment.get("type") != "queued_command" or attachment.get("commandMode") != "prompt"
        or not _origin_is_human(attachment.get("origin")) or attachment.get("humanTurn", True) is not True
        or any(row.get(flag) for row in (record, attachment) for flag in _MACHINE_FLAGS)
    ):
        return None
    message = {"role": "user", "content": attachment.get("prompt")}
    return _project({**record, "type": "user", "message": message}, session_id, turn_id)


_REPLY_NEEDLES = (b'"userFeedback"', b'"answers"')


def _reply_in_dialog(record: dict[str, Any]) -> str | None:
    """Return what the user typed or picked in a dialog of Claude Code, or None for any other row.

    Such words never appear as a prompt: the comment given while rejecting a tool call or a plan, and the
    answers to a question dialog, are stored on the tool result.
    """
    if record.get("type") != "user" or record.get("isSidechain"):
        return None
    comment = record.get("userFeedback")
    if isinstance(comment, str) and record.get("toolDenialKind") == "user-rejected":
        return comment.strip() or None
    result = record.get("toolUseResult")
    if not isinstance(result, dict) or not isinstance(result.get("questions"), list):
        return None
    answers = result.get("answers")
    lines = [f"{question} → {answer}" for question, answer in answers.items()
             if isinstance(answer, str) and answer.strip()] if isinstance(answers, dict) else []
    return "\n".join(lines) or None


def _instant(value: Any) -> float | None:
    """Return the POSIX time of an ISO 8601 string (local time without an offset), or None."""
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _sent_again(sent: dict[str, float], text: str, when: float, *, queued: bool) -> bool:
    """Report whether a queued prompt was sent once more right after, walking one session from its end.

    ``sent`` collects the texts of the walk; call this for each of the user's own rows.
    """
    text = text.strip()
    if queued and 0 <= sent.get(text, float("inf")) - when <= _RESEND_S:
        return True
    sent[text] = when
    return False
