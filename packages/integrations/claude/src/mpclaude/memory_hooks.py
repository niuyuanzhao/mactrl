"""Claude Code hooks and the command line of personal memory.

- ``SessionStart`` tells a session what holds here and which skills exist.
- ``UserPromptSubmit`` ends a running review, registers any review veto, and adds relevant memories.
- ``Stop`` counts the turn and starts a review only if due and permitted.

None of them calls a model. A fault in memory is written to a log and never disturbs the session.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mpcore.fs import file_lock

from . import memory_review as review
from .memory_prompts import standing_text
from .memory_skills import SkillLibrary
from .memory_store import (
    REPLY_TAIL, START_SKILL_CHARS, Anchors, MemoryNotReady, MemoryStore, Reading, Source, entry_line, state_folder,
)
from .memory_sync import back_up, copy_due, export, tidy, tidy_due

SKILLS_DIR = "skills"
ERROR_LOG_BYTES = 256 * 1024
_TAIL_BYTES = 64 * 1024
# Folders of programs that drive Claude Code themselves; what happens there is not the user's work.
_SCRATCH = ("/private/tmp", "/private/var")
# How a message begins that Claude Code or another agent wrote into the session, not the user.
_NOT_THE_USER = re.compile(r"(?:Another Claude session sent[^\n]*\s*)?<(?:agent-message|cross-session-message|task-notification|system-reminder)\b|\[SYSTEM NOTIFICATION")
# Match a direct instruction, not every mention of a veto phrase in a user's prompt.
_VETO_PUNCTUATION = re.compile(r"[.!！。;；、,，]+$")
_ZH_VETO = re.compile(
    r"(?:(?:这次|这件事|这个|这条|这段|这回|这一轮|这些|以上)[，,]?\s*)?(?:请\s*)?"
    r"(?:不要|别|不用)\s*(?:记住|记下|记到记忆里|存到记忆里)"
    r"(?:这次(?:的内容)?|这件事|这个|这条|这段|这些(?:内容)?|它|了)?"
)
_EN_VETO = re.compile(
    r"(?:please,?\s+)?(?:don['’]t|do not)\s+remember"
    r"(?:\s+(?:this(?: (?:turn|task|conversation|one))?|that|it|anything))?"
    r"(?:,?\s+please)?", re.IGNORECASE,
)
_VETO_CONTEXT = "The user asked not to remember this turn. Do not save its content to memory or skills."


def _veto_prompt(prompt: str) -> bool:
    text = prompt.strip()
    if not text or len(text) > 160 or len(text.splitlines()) != 1 or any(char in text for char in '`"“”「」[]<>:：'):
        return False
    text = _VETO_PUNCTUATION.sub("", text).rstrip()
    return bool(_ZH_VETO.fullmatch(text) or _EN_VETO.fullmatch(text))


def memory_folder(store: MemoryStore) -> Path | None:
    """The synchronized folder that ``setup`` recorded."""
    folder = store.meta("folder")
    return Path(folder) if folder else None


def skill_library(store: MemoryStore) -> SkillLibrary | None:
    """The skills in the synchronized folder, or None when no folder is configured."""
    folder = memory_folder(store)
    return SkillLibrary(folder / SKILLS_DIR) if folder else None


def ignored(directory: str) -> bool:
    """Whether sessions of a folder keep no memory: temporary folders and those of the explanation panel."""
    place = os.path.realpath(directory)
    return "explain-cwd" in place or any(place == root or place.startswith(root + "/") for root in _SCRATCH)


# -- hooks ---------------------------------------------------------------------------------------------------


def run_hook(text: str, env: Mapping[str, str] | None = None) -> str:
    """Handle one hook payload and return what to print, an empty string for nothing."""
    source = os.environ if env is None else env
    if source.get(review.REVIEW_ENV):
        return ""
    state = state_folder(source)
    try:
        payload = json.loads(text)
        session, directory = str(payload.get("session_id") or ""), str(payload.get("cwd") or "")
        handler = _HANDLERS.get(str(payload.get("hook_event_name")))
        if handler is None or not session or not directory or ignored(directory):
            return ""
        review.session_file(state, session)
        with MemoryStore(state) as store:
            answer = handler(store, Anchors.of(directory, state), session, payload)
        return json.dumps(answer, ensure_ascii=False) if answer else ""
    except MemoryNotReady:
        return ""
    except Exception as exc:  # noqa: BLE001 - a memory fault must not disturb the session
        _note(state, f"{type(exc).__name__}: {exc}")
        return ""


def _note(state: Path, message: str) -> None:
    try:
        log = state / "errors.log"
        if log.is_file() and log.stat().st_size > ERROR_LOG_BYTES:
            log.write_text("")
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {message[:500]}\n")
    except OSError:
        pass


def on_start(store: MemoryStore, anchors: Anchors, session: str, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """Inject standing memory; a fresh or cleared session also starts a new review generation."""
    source = payload.get("source")
    if source in ("startup", "clear"):
        review.begin_turn(store.state, session, veto=False)
        review.cancel_review(store.state, session)
        review.begin_count(store.state, session, str(payload.get("model") or ""))
    if source == "resume" and store.knows(session):
        return None
    if (library := skill_library(store)) is not None:
        library.sync(store)
    reading = store.read_start(anchors, session, keep_scopes=source == "compact")
    if tidy_due(store) or copy_due(store):
        review.start_worker(store.state, "upkeep")
    return _context("SessionStart", standing_text(start_block(anchors, reading), skill_lines(reading)))


def on_prompt(store: MemoryStore, anchors: Anchors, session: str, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """Invalidate the old review, register a direct user veto, and inject relevant memory."""
    prompt = str(payload.get("prompt") or "")
    if _NOT_THE_USER.match(prompt.lstrip()):
        return None
    veto = _veto_prompt(prompt)
    review.begin_turn(store.state, session, veto=veto)
    review.cancel_review(store.state, session)
    answer: dict[str, Any] = {}
    reading = store.read_turn(anchors, session, prompt, _last_reply(str(payload.get("transcript_path") or "")))
    standing = store.standing(anchors, session)
    context = [turn_block(reading, standing)] if reading.entries or reading.skills or standing else []
    if veto:
        context.append(_VETO_CONTEXT)
    if context:
        answer = _context("UserPromptSubmit", "\n\n".join(context))
    notice = review.session_file(store.state, session, ".notice")
    if notice.is_file():
        answer["systemMessage"] = notice.read_text(encoding="utf-8")
        notice.unlink()
    return answer or None


def on_stop(store: MemoryStore, anchors: Anchors, session: str, payload: Mapping[str, Any]) -> None:
    """Count the finished turn, scheduling a permitted review or lightweight upkeep if due."""
    try:
        turn, veto = review.review_turn(store.state, session)
        enabled = not veto and review.auto_review_enabled(store.state)
    except (OSError, ValueError) as exc:
        _note(store.state, f"auto-review paused: {exc}")
        turn, enabled = "", False
    transcript = Path(str(payload.get("transcript_path") or ""))
    kind = review.due_review(store.state, session, transcript, enabled=enabled) if transcript.is_file() else ""
    if kind:
        review.start_worker(store.state, "review", session, str(transcript), str(payload["cwd"]), kind, "--turn", turn)
    elif tidy_due(store) or copy_due(store):
        review.start_worker(store.state, "upkeep")


_HANDLERS = {"SessionStart": on_start, "UserPromptSubmit": on_prompt, "Stop": on_stop}


def _context(event: str, text: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def start_block(anchors: Anchors, reading: Reading) -> str:
    """The entries that hold from the start, and where the others can be found."""
    lines = [f"This session: project `{anchors.project.name}` ({anchors.project_id}), computer `{anchors.machine}` ({anchors.machine_id}).", ""]
    lines += ["Holds here:", *map(entry_line, reading.entries)] if reading.entries else ["Nothing is stored for this place yet."]
    if reading.hidden:
        lines.append(f"({reading.hidden} more entries hold here; memory_explore finds them.)")
    if reading.elsewhere:
        lines += ["", "Stored for other work, shown when a message turns to it: " + ", ".join(f"{scope} ({count})" for scope, count in reading.elsewhere)]
    return "\n".join(lines)


def skill_lines(reading: Reading) -> list[str]:
    """One line per skill, most recently used first; those beyond the limit are only counted."""
    lines, room = [], START_SKILL_CHARS
    for skill in reading.skills:
        line = f"- {skill['title']}: {skill['summary']}"
        if len(line) > room:
            break
        lines.append(line)
        room -= len(line) + 1
    rest = len(reading.skills) - len(lines)
    return [*lines, f"({rest} more: skills_list)"] if rest else lines


def turn_block(reading: Reading, standing: Sequence[str] = ()) -> str:
    """What one message adds: a reminder of what always holds, then the entries it touches."""
    lines = [entry_line(row) for row in reading.entries]
    lines += [f"- [skill] {skill['title']}: {skill['summary']} Load it with skill_view before this kind of work." for skill in reading.skills]
    if lines:
        lines.insert(0, "This message touches things the user settled earlier:")
    if standing:
        lines.insert(0, "Always holds, also for this message: " + "; ".join(standing))
    return "\n".join(["<personal-memory>", *lines, "</personal-memory>"])


def _last_reply(transcript: str) -> str:
    """The end of the assistant's last text, read from the tail of the session file."""
    if not transcript or not os.path.isfile(transcript):
        return ""
    with open(transcript, "rb") as handle:
        handle.seek(max(0, os.fstat(handle.fileno()).st_size - _TAIL_BYTES))
        lines = handle.read().split(b"\n")
    for line in reversed(lines):
        if b'"assistant"' not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if record.get("type") != "assistant" or record.get("isSidechain"):
            continue
        text = "\n".join(block["text"] for block in record["message"].get("content") or () if isinstance(block, dict) and block.get("type") == "text")
        if text.strip():
            return text.strip()[-REPLY_TAIL:]
    return ""


# -- background work -----------------------------------------------------------------------------------------


def run_worker_review(state: Path, session: str, transcript: Path, directory: str, kind: str, *, turn: str | None = None) -> dict[str, Any]:
    """Run the queued review for its turn, leaving a user notice if it changed anything."""
    with MemoryStore(state) as store:
        before = store.last_change()
    outcome = review.run_review(state, session, transcript, directory, kind, turn=turn)
    if outcome["ended"] == "busy":
        return outcome
    with MemoryStore(state) as store:
        changes = store.changes_since(before, actor="review", session=session)
    if changes:
        review.session_file(state, session, ".notice").write_text("记忆：" + "；".join(changes), encoding="utf-8")
    upkeep(state)
    return outcome


def upkeep(state: Path) -> dict[str, Any]:
    """Tidy once a day, refresh the readable pages, and copy the store to the synchronized folder. One at a time."""
    try:
        with file_lock(state / ".upkeep.lock", blocking=False), MemoryStore(state) as store:
            done: dict[str, Any] = {"tidied": tidy(store)} if tidy_due(store) else {}
            if (folder := memory_folder(store)) is not None:
                try:
                    done["copied"] = back_up(store, folder)
                    done["pages"] = export(store, folder)
                except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                    _note(state, f"copy: {exc}")
                    done["error"] = str(exc)
            review.trim_logs(state)
            return done
    except BlockingIOError:
        return {"busy": True}


# -- command line --------------------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    """``mpclaude-memory``: the hooks' entry point, setup, and looking at or correcting what is stored."""
    parser = argparse.ArgumentParser(prog="mpclaude-memory", description="Personal memory for Claude Code.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("hook", help="handle one hook payload from stdin")
    gate = commands.add_parser("gate", help="answer the tool check of a review")
    gate.add_argument("--kind", default="", help="trusted review kind: memory, skill, or both")
    setup = commands.add_parser("setup", help="create or restore the store and install or remove the hooks, as configured")
    setup.add_argument("--dry-run", action="store_true")
    setup.add_argument("--json", action="store_true")
    setup.add_argument("--remove", action="store_true", help="remove hooks and server, keep what is stored")
    worker = commands.add_parser("review", help="review a session (started in the background)")
    worker.add_argument("session")
    worker.add_argument("transcript", type=Path)
    worker.add_argument("directory")
    worker.add_argument("kind", choices=tuple(review.REVIEW_PROMPTS))
    worker.add_argument("--turn", help="prompt generation at scheduling time")
    commands.add_parser("upkeep", help="tidy, export and copy now if due")
    commands.add_parser("status", help="show what is stored and how the last reviews ended")
    commands.add_parser("search", help="search all entries").add_argument("query")
    for name, text in (("show", "show one entry or scope in full"), ("retire", "end an entry"),
                       ("undo", "undo the last change of an entry, or of a skill given as skill:<name>")):
        commands.add_parser(name, help=text).add_argument("id")
    args = parser.parse_args(argv)
    if args.command == "hook":
        sys.stdout.write(run_hook(sys.stdin.read()))
        return 0
    if args.command == "gate":
        try:
            payload = json.load(sys.stdin)
        except ValueError:
            payload = None
        print(json.dumps(review.gate(payload if isinstance(payload, dict) else {}, kind=args.kind)))
        return 0
    if args.command == "setup":
        from .phases import run_memory_phase

        result = run_memory_phase(None, dry_run=args.dry_run, remove=args.remove)
        print(json.dumps(result, ensure_ascii=False) if args.json
              else "\n".join(filter(None, [*result["actions"], result["message"]])) or result["status"])
        return 1 if result["status"] == "failed" else 0
    state = state_folder()
    try:
        if args.command == "review":
            answer: Any = run_worker_review(state, args.session, args.transcript, args.directory, args.kind, turn=args.turn)
        elif args.command == "upkeep":
            answer = upkeep(state)
        else:
            with MemoryStore(state) as store:
                answer = _look(store, args)
    except (MemoryNotReady, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(json.dumps(answer, ensure_ascii=False, indent=1))
    return 0


def _look(store: MemoryStore, args: argparse.Namespace) -> Any:
    anchors, user = Anchors.of(os.getcwd(), store.state), Source("user")
    if args.command == "search":
        return store.explore(anchors, args.query)
    if args.command == "show":
        return store.explore(anchors, scope=args.id)
    if args.command == "retire":
        return store.retire(args.id, source=user)
    if args.command == "undo":
        return undo(store, skill_library(store), args.id, user)
    return {**store.summary(), "reviews": review.recent(store.state)}


def undo(store: MemoryStore, library: SkillLibrary | None, target: str, source: Source) -> dict[str, Any]:
    """Undo the latest change of an entry, or of a skill named ``skill:<name>``."""
    if target.startswith("skill:"):
        if library is None:
            raise ValueError("no skill folder is configured")
        return library.rollback(store, target.removeprefix("skill:"), source)
    return store.rollback(target, source=source)


if __name__ == "__main__":
    raise SystemExit(main())
