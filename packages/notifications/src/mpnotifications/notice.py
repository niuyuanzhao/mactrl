"""Bell notification copy: transcript tail facts, an optional model summary, and the final title/body/tag."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any

import httpx

from mpnotifications.messages import NotificationMessages

_LOG = logging.getLogger(__name__)

TAIL_CHUNK = 64 * 1024
TAIL_CHUNK_MAX = 4 * 1024 * 1024
PENDING_TAIL_CAP = 32 * 1024 * 1024
CONTEXT_TAIL_CAP = 8 * 1024 * 1024
HEAD_LINES = 500
TRANSCRIPT_MAX_AGE_S = 300.0
DEFAULT_SUMMARY_TIMEOUT_S = 4.0
SUMMARY_LINE_CHARS = 40
ACTION_WIDTH = 56
_SESSION_ID = re.compile(r"[0-9A-Za-z-]{8,64}")
_ARG_KEYS = ("command", "file_path", "path", "pattern", "url", "prompt")
_CONTEXT_ARG_KEYS = ("command", "file_path", "path", "pattern", "url")
_CMD_READONLY = frozenset({
    "ls", "echo", "pwd", "cat", "true", "sleep", "printf", "tail", "head", "wc", "sort", "uniq", "grep",
    "less", "tr", "column", "jq", "date",
})
_CMD_WRAPPER = re.compile(r"^(timeout\s+\d+\S*|setsid|nohup|exec|command|env(\s+\w+=\S+)+)\s+")
_CMD_NULLREDIR = re.compile(r"\s*(?:\d?>{1,2}\s*/dev/null|&>\s*/dev/null|2>&1)")
_CMD_SPLIT = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")
_ROW_STRIP = " 　-·:：\"'“”「」【】"
_STATE_REST_STRIP = " 　:：,，、-·"

Summarizer = Callable[[str], str]


def lines_from_end(path: Path, max_bytes: int, stats: dict[str, Any] | None = None) -> Iterator[bytes]:
    """Yield complete lines from the end of a file (last line first), reading at most ``max_bytes``.

    A partial line left at the byte cap is not yielded; ``stats`` records bytes read and ``capped``.
    """
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        pos = handle.tell()
        left, chunk, carry = max_bytes, TAIL_CHUNK, b""
        while pos > 0:
            if left <= 0:
                if stats is not None:
                    stats["capped"] = True
                return
            size = min(chunk, pos, left)
            pos -= size
            left -= size
            handle.seek(pos)
            data = handle.read(size)
            if stats is not None:
                stats["read"] = stats.get("read", 0) + len(data)
            parts = (data + carry).split(b"\n")
            carry = parts[0]
            yield from reversed(parts[1:])
            chunk = min(chunk * 2, TAIL_CHUNK_MAX)
        yield carry


def _first_arg(tool_input: Any, keys: tuple[str, ...], limit: int) -> str:
    if not isinstance(tool_input, dict):
        return ""
    for key in keys:
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())[:limit]
    return ""


def pending_tool(path: Path) -> tuple[str, str] | None:
    """Return (tool name, argument excerpt) for a tool_use in the last assistant entry that has no result yet."""
    after: list[bytes] = []
    blocks: list[Any] | None = None
    stats: dict[str, Any] = {}
    for raw in lines_from_end(path, PENDING_TAIL_CAP, stats):
        if b'"assistant"' in raw:
            try:
                record = json.loads(raw)
            except ValueError:
                record = None
            message = record.get("message") if isinstance(record, dict) else None
            if isinstance(message, dict) and message.get("role") == "assistant" and isinstance(message.get("content"), list):
                blocks = message["content"]
                break
        after.append(raw)
    if blocks is None and stats.get("capped"):
        _LOG.warning("Bell notice: no assistant entry in the last %d KiB of the transcript.", PENDING_TAIL_CAP // 1024)
    if not blocks:
        return None
    tail = b"\n".join(reversed(after)).decode("utf-8", "replace")
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        tool_id = block.get("id")
        if tool_id and tool_id in tail:
            continue
        return str(block.get("name") or "?"), _first_arg(block.get("input"), _ARG_KEYS, 600)
    return None


def recent_context(path: Path, messages: NotificationMessages, *, turns: int = 6, limit: int = 1500) -> str:
    """Return the last ``turns`` user/assistant text and tool-call lines as plain text (tool results excluded)."""
    newest: list[tuple[str, str]] = []
    for raw in lines_from_end(path, CONTEXT_TAIL_CAP):
        if b'"role"' not in raw:
            continue
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        message = record.get("message") if isinstance(record, dict) else None
        if not isinstance(message, dict) or message.get("role") not in ("user", "assistant"):
            continue
        who = messages.role_user if message["role"] == "user" else messages.role_assistant
        content = message.get("content")
        got: list[tuple[str, str]] = []
        if isinstance(content, str) and content.strip():
            got.append((who, content.strip()))
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and str(block.get("text") or "").strip():
                    got.append((who, str(block["text"]).strip()))
                elif block.get("type") == "tool_use":
                    arg = _first_arg(block.get("input"), _CONTEXT_ARG_KEYS, 120)
                    call = messages.tool_call.format(name=block.get("name"), arg=arg).replace(" ]", "]").strip()
                    got.append((messages.role_assistant, call))
        newest.extend(reversed(got))
        if len(newest) >= turns:
            break
    text = "\n".join(f"{who}: {line}" for who, line in reversed(newest[:turns]))
    return text[-limit:]


def compact_command(arg: str) -> str:
    """Shorten a shell command for display while keeping every segment that can have side effects."""
    text = " ".join((arg or "").split()).replace(os.path.expanduser("~"), "~")
    text = _CMD_NULLREDIR.sub("", text)
    keep: list[str] = []
    for part in _CMD_SPLIT.split(text):
        part = part.strip()
        while part:
            match = _CMD_WRAPPER.match(part)
            if not match:
                break
            part = part[match.end():]
        if not part:
            continue
        head = part.split()[0].lstrip("\"'")
        if head in _CMD_READONLY and not any(marker in part for marker in (">", "$(", "`")):
            continue
        keep.append(part)
    return " ; ".join(keep) or text


def format_action(name: str, arg: str, width: int = ACTION_WIDTH) -> str:
    """Render ``tool + argument`` on one line, eliding the middle so both ends stay visible."""
    text = f"{name} {compact_command(arg)}".strip()
    if len(text) <= width:
        return text
    head = width * 3 // 5
    return text[:head] + "…" + text[-(width - head - 1):]


def _states(messages: NotificationMessages) -> tuple[str, str, str]:
    return messages.state_waiting_approval, messages.state_waiting_answer, messages.state_done


def parse_summary(output: str, messages: NotificationMessages) -> tuple[str, str]:
    """Parse the model's two-line answer into (known state word or "", one bounded sentence)."""
    prefix = re.compile(messages.summary_row_prefix, re.IGNORECASE)
    rows = []
    for row in (output or "").replace("**", "").splitlines():
        row = prefix.sub("", " ".join(row.split())).strip(_ROW_STRIP)
        if row:
            rows.append(row)
    state, line = "", ""
    for row in rows:
        hit = next((s for s in _states(messages) if row.startswith(s)), "")
        if hit and not state:
            state = hit
            rest = row[len(hit):].strip(_STATE_REST_STRIP)
            if rest and not line:
                line = rest
            continue
        if not line:
            line = row
    if len(line) > SUMMARY_LINE_CHARS:
        line = line[:SUMMARY_LINE_CHARS - 1] + "…"
    return state, line


def align_state(state: str, pending: tuple[str, str] | None, messages: NotificationMessages) -> str:
    """Let the transcript fact (an unanswered tool_use) override a contradicting model state."""
    approval, answer, done = _states(messages)
    if not state:
        return approval if pending else messages.state_waiting_reply
    if pending and state == done:
        return approval
    if not pending and state == approval:
        return answer
    return state


def compose_notice(
    proj: str, win: str, state: str, line: str, action: str, messages: NotificationMessages,
) -> tuple[str, str, str]:
    """Build (title, body, tag): ``<project> · <state>``, reason then action rows, one tag per project."""
    name = os.path.basename((proj or "").rstrip("/")) or win or messages.default_name
    title = f"{name} · {state}" if state else name
    rows: list[str] = []
    for row in (line, action):
        row = (row or "").strip()
        if row and row not in rows:
            rows.append(row)
    return title, "\n".join(rows) or messages.fallback_body, "bell:" + (proj or win or "-")


def gateway_summarizer(url: str, model: str, *, client_label: str, timeout_s: float = DEFAULT_SUMMARY_TIMEOUT_S) -> Summarizer:
    """Return a prompt -> text function posting one user message to an Anthropic-compatible gateway."""

    def summarize(prompt: str) -> str:
        body = {"model": model, "max_tokens": 300, "messages": [{"role": "user", "content": prompt}]}
        headers = {"x-api-key": client_label, "anthropic-version": "2023-06-01"}
        with httpx.Client(timeout=timeout_s, trust_env=False, follow_redirects=False) as client:
            response = client.post(url, json=body, headers=headers)
            response.raise_for_status()
            data = response.json()
        return "".join(
            block.get("text", "") for block in data.get("content", [])
            if isinstance(block, dict) and block.get("type") == "text"
        )

    return summarize


class BellNoticeComposer:
    """Compose bell notifications from the right transcript; every failure degrades to structural facts."""

    def __init__(
        self,
        sessions_root: Path | None,
        messages: NotificationMessages,
        summarize: Summarizer | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._root = Path(os.path.realpath(sessions_root)) if sessions_root is not None else None
        self._messages = messages
        self._summarize = summarize
        self._clock = clock

    @property
    def messages(self) -> NotificationMessages:
        """Return the active localized message catalog."""
        return self._messages

    def find_transcript(self, proj_dir: str) -> Path | None:
        """Return the most recently active transcript whose recorded cwd is ``proj_dir`` or below it."""
        if not proj_dir or self._root is None:
            return None
        directory = self._root / re.sub(r"[^a-zA-Z0-9]", "-", proj_dir)
        best: tuple[float, Path] | None = None
        try:
            for entry in os.scandir(directory):
                if not entry.name.endswith(".jsonl") or not entry.is_file():
                    continue
                age = self._clock() - entry.stat().st_mtime
                if age <= TRANSCRIPT_MAX_AGE_S and (best is None or age < best[0]):
                    best = (age, Path(entry.path))
        except OSError:
            return None
        if best is None:
            return None
        prefix = proj_dir.rstrip("/") + "/"
        try:
            with open(best[1], encoding="utf-8", errors="replace") as handle:
                for index, raw in enumerate(handle):
                    if index >= HEAD_LINES:
                        break
                    if '"cwd"' not in raw:
                        continue
                    try:
                        cwd = json.loads(raw).get("cwd") or ""
                    except (ValueError, AttributeError):
                        continue
                    if cwd == proj_dir or (isinstance(cwd, str) and cwd.startswith(prefix)):
                        return best[1]
        except OSError:
            return None
        return None

    def session_transcript(self, sid: str) -> Path | None:
        """Return the unique ``<root>/*/<sid>.jsonl`` transcript, or None when missing or ambiguous."""
        if not sid or self._root is None or not _SESSION_ID.fullmatch(sid):
            return None
        try:
            found = [p for d in os.scandir(self._root) if d.is_dir() and (p := Path(d.path) / f"{sid}.jsonl").is_file()]
        except OSError:
            return None
        return found[0] if len(found) == 1 else None

    def summary(self, context: str, pending: tuple[str, str] | None) -> tuple[str, str]:
        """Ask the summarizer for (state, sentence); return ("", "") when disabled, empty, or failed."""
        if self._summarize is None or (not context.strip() and not pending):
            return "", ""
        stuck = self._messages.stuck_block.format(tool=pending[0], arg=pending[1][:160]) if pending else ""
        prompt = self._messages.summary_prompt.format(
            context=context, stuck=stuck, states=" / ".join(_states(self._messages)),
        )
        try:
            state, line = parse_summary(self._summarize(prompt), self._messages)
        except Exception as exc:
            _LOG.warning("Bell notice summary failed; using transcript facts only (%s).", type(exc).__name__)
            return "", ""
        if any(phrase.lower() in line.lower() for phrase in self._messages.dismissive_phrases):
            _LOG.warning("Bell notice summary dropped: it told the user no action is needed.")
            line = ""
        return state, line

    def compose(
        self, proj: str, win: str, transcript: Path | None = None, state: str | None = None, sid: str = "",
    ) -> tuple[str, str, str]:
        """Return (title, body, tag) for one bell; never raises for transcript or summary failures."""
        path = transcript or (self.session_transcript(sid) if sid else None) or self.find_transcript(proj)
        context, pending = "", None
        if path is not None:
            try:
                context, pending = recent_context(path, self._messages), pending_tool(path)
            except OSError as exc:
                _LOG.warning("Bell notice could not read the transcript (%s).", type(exc).__name__)
        guess, line = self.summary(context, pending)
        final_state = state or align_state(guess, pending, self._messages)
        return compose_notice(proj, win, final_state, line, format_action(*pending) if pending else "", self._messages)
