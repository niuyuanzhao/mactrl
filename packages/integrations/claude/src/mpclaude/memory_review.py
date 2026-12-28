"""Learning from finished work: every ten messages or ten model steps, a hidden fork of the session reviews it.

The fork sees the conversation as the session does and may only use the memory server's tools. It is given the live part
of the session file, so the size of the file does not matter. It ends at once when the user writes again. A review that
fails or is refused is noted in the log and never repeated.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from mpcore.fs import file_lock, load_json_object, write_json_private
from mptranscripts.rows import is_own_words
from mptranscripts.tail import live_start

from .memory_prompts import REVIEW_PROMPTS
from .settings import config_dir

REVIEW_ENV = "MPCLAUDE_MEMORY_REVIEW"  # set to the reviewed session inside the fork
MESSAGES, STEPS = 10, 10
MAX_MODEL_CALLS = 16
CANCEL_SECONDS = 2.0
LOG_NAME = "reviews.jsonl"
LOG_BYTES = 512 * 1024
SESSION_FILE_SECONDS = 30 * 24 * 60 * 60
COPY_SECONDS = 24 * 60 * 60
_COPIES = "review-"
_SERVER = "mcp__memory__"
ALLOWED_TOOLS = frozenset(_SERVER + name for name in (
    "memory_explore", "memory_save", "memory_except", "memory_retire", "skills_list", "skill_view", "skill_manage", "session_search")) | {"ToolSearch"}  # which only loads the descriptions of the others
_MODEL_ENV = re.compile(r"ANTHROPIC_(?:\w+_)?MODEL")
_LONG_CONTEXT = re.compile(r"\[1m\]$", re.IGNORECASE)
_SESSION = re.compile(r"[A-Za-z0-9_-]{1,80}")
# What ties a process to the session that started it. The fork must not answer in that session's name.
_SESSION_ENV = re.compile(r"CLAUDECODE|CLAUDE_PID|CLAUDE_JOB_DIR|CLAUDE_CODE_(?:SESSION|MESSAGING|CHILD|ENTRYPOINT).*")


def session_file(state: Path, session: str, suffix: str = ".json") -> Path:
    """Where the hooks keep something about one session; raises ``ValueError`` for an id that is not a plain name."""
    if not _SESSION.fullmatch(session):
        raise ValueError("unusable session id")
    return state / "sessions" / f"{session}{suffix}"


# -- counting ------------------------------------------------------------------------------------------------


def begin_count(state: Path, session: str, model: str = "") -> None:
    """Start counting a new session from the first line of its file."""
    write_json_private(session_file(state, session), {"file": None, "offset": 0, "messages": 0, "steps": 0, "last": "", "model": model})


def due_review(state: Path, session: str, transcript: Path) -> str:
    """Count what a finished turn added; return ``memory``, ``skill``, ``both`` or an empty string.

    A session that was not counted from its start begins at the present end of its file, which can be very large.
    """
    file = session_file(state, session)
    count = load_json_object(file, missing=None, on_invalid="default")
    if count is None:
        begin_count(state, session)
        now = transcript.stat()
        write_json_private(file, {**load_json_object(file), "file": now.st_ino, "offset": now.st_size})
        return ""
    for record in _new_records(transcript, count):
        _count(count, record)
    memory, skill = count["messages"] >= MESSAGES, count["steps"] >= STEPS
    if memory:
        count["messages"] = 0
    if skill:
        count["steps"] = 0
    write_json_private(file, count)
    return "both" if memory and skill else "memory" if memory else "skill" if skill else ""


def _new_records(transcript: Path, count: dict[str, Any]) -> Iterator[dict[str, Any]]:
    with open(transcript, "rb") as handle:
        now = os.fstat(handle.fileno())
        if count.get("file") not in (None, now.st_ino) or count["offset"] > now.st_size:  # replaced: the old position means nothing here
            count["offset"] = now.st_size
        count["file"] = now.st_ino
        handle.seek(count["offset"])
        for line in handle:
            if not line.endswith(b"\n"):
                return
            count["offset"] += len(line)
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and not record.get("isSidechain"):
                yield record


def _count(count: dict[str, Any], record: Mapping[str, Any]) -> None:
    """Add one line of a session file. Saving something by itself puts the matching review off."""
    if record.get("type") == "user" and is_own_words(dict(record)):
        count["messages"] += 1
        return
    message = record.get("message")
    if record.get("type") != "assistant" or not isinstance(message, dict) or message.get("model") == "<synthetic>":
        return
    if message.get("id") != count["last"]:
        count["last"] = message.get("id")
        count["steps"] += 1
    for block in message.get("content") or ():
        name = block.get("name") if isinstance(block, dict) and block.get("type") == "tool_use" else ""
        if name == _SERVER + "memory_save":
            count["messages"] = 0
        elif name == _SERVER + "skill_manage":
            count["steps"] = 0


# -- reviewing -----------------------------------------------------------------------------------------------


def start_worker(state: Path, *arguments: str) -> None:
    """Run a ``mpclaude-memory`` command on its own, so that the hook can return."""
    with open(state / "worker.log", "ab") as log:
        subprocess.Popen([sys.executable, "-m", "mpclaude.memory_hooks", *arguments], stdin=subprocess.DEVNULL, stdout=log,
                         stderr=log, start_new_session=True)


def claude_command() -> str:
    """The Claude Code program: the one the session runs, unless an update has removed it."""
    running = os.environ.get("CLAUDE_CODE_EXECPATH") or ""
    return running if os.access(running, os.X_OK) and os.path.isfile(running) else shutil.which("claude") or "claude"


def _model_option(model: str) -> tuple[str, ...]:
    """The session's model, written the way the settings write it.

    Claude Code reports a model without its ``[1m]`` mark. Repeating that name would give the fork the short context
    window, where a long conversation no longer fits. The settings name the same model with the mark, either directly
    or as what an alias such as ``opus`` stands for.
    """
    if not model:
        return ()
    settings = load_json_object(config_dir() / "settings.json", missing={}, on_invalid="default", default={})
    declared = settings.get("env")
    names = [settings.get("model"), *(value for source in (declared if isinstance(declared, dict) else {}, os.environ)
                                      for name, value in source.items() if _MODEL_ENV.fullmatch(name))]
    marked = (str(name) for name in names if name and _LONG_CONTEXT.sub("", str(name)) == model != name)
    return ("--model", next(marked, model))


def _effort_option() -> tuple[str, ...]:
    """The session's effort level, which Claude Code tells its hooks. With another one the prompt cache would not match."""
    effort = os.environ.get("CLAUDE_EFFORT") or ""
    return ("--effort", effort) if effort in ("low", "medium", "high", "xhigh", "max") else ()


def review_command(conversation: str, model: str) -> list[str]:
    """Arguments of the fork: it continues the conversation, a session id or file, is stored nowhere, exposes only the
    memory server directly, and asks the gate before every tool.
    """
    gate = {"matcher": "", "hooks": [{"type": "command", "command": f"{shlex.quote(sys.executable)} -m mpclaude.memory_hooks gate", "timeout": 10}]}
    mcp = {"mcpServers": {"memory": {"type": "stdio", "command": sys.executable, "args": ["-m", "mpclaude.memory_mcp"]}}}
    settings = {"hooks": {"PreToolUse": [gate]}, "env": {"ENABLE_TOOL_SEARCH": "false"}}
    return [claude_command(), "-p", "--resume", conversation, "--fork-session", "--no-session-persistence",
            "--max-turns", str(MAX_MODEL_CALLS),
            "--mcp-config", json.dumps(mcp), "--strict-mcp-config",
            "--settings", json.dumps(settings),
            "--output-format", "stream-json", "--verbose", *_model_option(model), *_effort_option()]


def run_review(state: Path, session: str, transcript: Path, directory: str, kind: str) -> dict[str, Any]:
    """Review one session and log how it ended. Only one review of a session runs at a time."""
    lock = session_file(state, session, ".review")
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        with file_lock(lock, blocking=False) as held:
            stop: list[Callable[[], None]] = []
            cancelled: list[bool] = []

            def on_term(*_signal: object) -> None:
                cancelled.append(True)
                for end in stop:
                    end()

            previous = signal.signal(signal.SIGTERM, on_term)
            try:
                os.ftruncate(held, 0)
                os.pwrite(held, str(os.getpid()).encode(), 0)
                with tempfile.TemporaryDirectory(prefix=_COPIES, dir=state) as folder:
                    outcome = _review(state, session, live_copy(transcript, Path(folder)), directory, kind, stop, cancelled)
            finally:
                signal.signal(signal.SIGTERM, previous)
    except BlockingIOError:
        outcome = {"ended": "busy"}
    return note_review(state, session, kind, outcome)


def live_copy(transcript: Path, folder: Path) -> Path:
    """Copy the part of a session file that Claude Code would load. A fork of the copy sends the same conversation, while
    a fork of a session file beyond 4 GB would first read all of it into memory.
    """
    copy = folder / f"{uuid.uuid4()}.jsonl"
    with open(transcript, "rb") as source, open(copy, "wb") as target:
        source.seek(live_start(source))
        shutil.copyfileobj(source, target)
    return copy


def note_review(state: Path, session: str, kind: str, outcome: Mapping[str, Any]) -> dict[str, Any]:
    """Write how a review ended to the log and return that line."""
    entry = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "session": session, "kind": kind, **outcome}
    with open(state / LOG_NAME, "a", encoding="utf-8") as log:
        log.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def _review(state: Path, session: str, conversation: Path, directory: str, kind: str, stop: list[Callable[[], None]], cancelled: Sequence[bool]) -> dict[str, Any]:
    started = time.monotonic()
    model = (load_json_object(session_file(state, session), missing={}, on_invalid="default", default={}) or {}).get("model") or ""
    environment = {name: value for name, value in os.environ.items() if not _SESSION_ENV.fullmatch(name)}
    process = subprocess.Popen(
        review_command(str(conversation), model),
        cwd=directory,
        env={**environment, REVIEW_ENV: session, "ENABLE_TOOL_SEARCH": "false", "CLAUDE_PROJECT_DIR": directory},
        text=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    stop.append(process.terminate)
    if cancelled:  # the user wrote between the start of this worker and the start of the fork
        process.terminate()
    calls: list[str] = []
    last, result = "", {}
    try:
        process.stdin.write(REVIEW_PROMPTS[kind])
        process.stdin.close()
    except BrokenPipeError:
        pass
    for line in process.stdout:
        last = line.strip() or last
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "assistant":
            calls += [block["name"].removeprefix(_SERVER) for block in event["message"].get("content") or () if block.get("type") == "tool_use"]
        elif event.get("type") == "result":
            result = event
    code = process.wait()
    ended = "cancelled" if cancelled else "done" if code == 0 and result.get("subtype") == "success" else result.get("subtype") or "failed"
    usage = result.get("usage") or {}
    return {"ended": ended, "exit": code, "seconds": round(time.monotonic() - started, 1), "calls": calls,
            "tokens": {name: usage[name] for name in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens") if name in usage},
            "said": str(result.get("result") or ("" if result else last))[:300]}


def cancel_review(state: Path, session: str) -> bool:
    """End the review of a session, waiting two seconds at most; return whether one was running."""
    lock = session_file(state, session, ".review")
    if not lock.is_file():
        return False
    deadline, asked = time.monotonic() + CANCEL_SECONDS, False
    while True:
        try:
            with file_lock(lock, blocking=False):
                return asked
        except BlockingIOError:
            pass
        if not asked and (worker := lock.read_text().strip()).isdigit():
            asked = True
            try:
                os.kill(int(worker), signal.SIGTERM)  # the lock is held, so this is still the worker
            except ProcessLookupError:
                pass
        if time.monotonic() >= deadline:
            return True
        time.sleep(0.05)


def recent(state: Path, count: int = 10) -> list[dict[str, Any]]:
    """How the last reviews ended, newest last."""
    log = state / LOG_NAME
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()[-count:]] if log.is_file() else []


def trim_logs(state: Path) -> None:
    """Keep the logs short, and drop the files of sessions that ended a month ago and copies that a killed review left."""
    for name in (LOG_NAME, "worker.log"):
        log = state / name
        if log.is_file() and log.stat().st_size > LOG_BYTES:
            kept = log.read_bytes()[-LOG_BYTES // 2:]
            log.write_bytes(kept[kept.find(b"\n") + 1:])
    for file in (state / "sessions").glob("*"):
        if time.time() - file.stat().st_mtime > SESSION_FILE_SECONDS:
            file.unlink(missing_ok=True)
    for folder in state.glob(_COPIES + "*"):
        if time.time() - folder.stat().st_mtime > COPY_SECONDS:
            shutil.rmtree(folder, ignore_errors=True)


def gate(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Answer the fork's ``PreToolUse`` hook: memory tools pass, everything else is refused."""
    name = str(payload.get("tool_name") or "")
    arguments = payload.get("tool_input")
    deleting = name == _SERVER + "skill_manage" and isinstance(arguments, dict) and arguments.get("action") == "delete"
    allowed = name in ALLOWED_TOOLS and not deleting
    reason = "memory review" if allowed else ("a review never deletes a skill" if deleting else "a review may only use the memory server's tools")
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow" if allowed else "deny", "permissionDecisionReason": reason}}
