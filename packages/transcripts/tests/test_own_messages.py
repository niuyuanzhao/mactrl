"""What the user wrote since the last compaction, read from the end of a session file."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from mptranscripts import OwnMessage, own_messages, own_messages_since_compaction

SID = "aaaaaaaa-bbbb-4ccc-8ddd-000000000001"


def _row(uid: str, text: Any, second: int, **fields: Any) -> dict[str, Any]:
    row = {"type": "user", "uuid": uid, "sessionId": SID, "timestamp": f"2026-01-01T12:{second // 60:02}:{second % 60:02}.000Z",
           "promptSource": "typed", "origin": {"kind": "human"}, "message": {"role": "user", "content": text}, **fields}
    return {key: value for key, value in row.items() if value is not None}


def _queued(uid: str, text: Any, second: int, **fields: Any) -> dict[str, Any]:
    attachment = {"type": "queued_command", "commandMode": "prompt", "origin": {"kind": "human"}, "prompt": text, **fields}
    return _row(uid, "", second, type="attachment", promptSource=None, origin=None, message=None, attachment=attachment)


def _answer(uid: str, text: str, second: int) -> dict[str, Any]:
    return _row(uid, "", second, type="assistant", promptSource=None, origin=None,
                message={"role": "assistant", "content": [{"type": "text", "text": text}]})


def _boundary(uid: str, second: int, **fields: Any) -> dict[str, Any]:
    return _row(uid, "", second, type="system", subtype="compact_boundary", promptSource=None, origin=None,
                message=None, content="Conversation compacted", **fields)


def _write(path: Path, *rows: dict[str, Any], mode: str = "a") -> Path:
    with path.open(mode, encoding="utf-8") as handle:
        handle.writelines(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in rows)
    return path


@pytest.fixture(params=[own_messages._BLOCK_BYTES, 64, 7])
def session(tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty session file, read in large blocks and in blocks far smaller than a line."""
    monkeypatch.setattr(own_messages, "_BLOCK_BYTES", request.param)
    return _write(tmp_path / f"{SID}.jsonl")


def _texts(path: Path, **options: Any) -> list[str]:
    return [message.text for message in own_messages_since_compaction(path, **options)]


def test_only_messages_after_the_last_compaction_are_returned_oldest_first(session: Path) -> None:
    _write(session, _row("u1", "first", 1), _answer("a1", "reply", 2), _queued("q1", "第一次补充", 3))
    assert own_messages_since_compaction(session) == (
        OwnMessage("2026-01-01T12:00:01.000Z", "first"), OwnMessage("2026-01-01T12:00:03.000Z", "第一次补充", "reply"),
    )
    _write(session, _boundary("c1", 4))
    assert own_messages_since_compaction(session) == ()
    _write(
        session,
        _row("summary", "summary of first", 5, promptSource=None, origin=None, isCompactSummary=True),
        _row("u2", "second\nwith a second line", 6),
        _boundary("c2", 7),
        _row("u3", 'why is there a "compact_boundary" row?', 8),
        _answer("a3", 'the type "compact_boundary" marks it', 9),
        # Delivered after a later row although it was typed before it.
        _row("u4", "typed second", 21),
        _queued("q4", "typed first", 20),
    )
    assert _texts(session) == ['why is there a "compact_boundary" row?', "typed first", "typed second"]


def test_the_rules_of_the_search_decide_whose_words_they_are(session: Path) -> None:
    _write(
        session, _boundary("c", 0),
        _row("accepted", "suggested", 1, promptSource="suggestion_accepted"),
        _row("system", "notice", 2, promptSource="system"),
        _row("unknown", "unknown", 3, promptSource=None, origin=None),
        _row("meta", "meta", 4, isMeta=True),
        _queued("peer", "peer", 5, origin={"kind": "peer"}, isMeta=True),
        _queued("task", "task", 6, commandMode="task-notification", origin={"kind": "task-notification"}),
        _queued("interrupted", "resent", 7),
        _row("resent", "resent", 20),
        _row("image", [{"type": "image", "source": {}}, {"type": "text", "text": "look at this"}], 30, promptSource="queued"),
        _row("undated", "undated", 31, timestamp=None),
        # A fork keeps the parent's session id on the rows it copied; they are part of this conversation.
        _row("copied", "from the parent", 32, sessionId="aaaaaaaa-bbbb-4ccc-8ddd-000000000002"),
        _boundary("side", 33, isSidechain=True),
    )
    assert _texts(session) == ["suggested", "resent", "look at this", "from the parent"]
    assert own_messages_since_compaction(session)[1].timestamp == "2026-01-01T12:00:20.000Z"


def test_a_torn_last_line_and_an_empty_file_are_harmless(session: Path) -> None:
    assert own_messages_since_compaction(session) == ()
    _write(session, _row("u1", "whole", 1))
    with session.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(_row("u2", "torn", 2))[:-5])
    assert _texts(session) == ["whole"]
    with pytest.raises(OSError):
        own_messages_since_compaction(session.with_name("missing.jsonl"))


def test_the_byte_bound_keeps_the_newest_messages(session: Path) -> None:
    _write(session, *(_row(f"u{n}", f"message {n}", n) for n in range(50)))
    line = len(json.dumps(_row("u49", "message 49", 49), separators=(",", ":"))) + 1
    # Two and a half lines fit: the cut one is dropped.
    assert _texts(session, max_bytes=line * 5 // 2) == ["message 48", "message 49"]
    assert _texts(session, max_bytes=line * 2) == ["message 48", "message 49"]
    assert _texts(session, max_bytes=line // 2) == []
    assert len(_texts(session, max_bytes=session.stat().st_size)) == 50


def test_only_the_last_window_of_a_large_file_is_read(tmp_path: Path) -> None:
    path = tmp_path / f"{SID}.jsonl"
    with path.open("wb") as handle:
        handle.seek(8 * 1024**3)  # A sparse file: reading it whole would take 8 GB of memory.
        handle.write(b"\n")
    _write(path, _boundary("c", 1), _row("u", "after", 2))
    reads: list[int] = []
    real = open

    class Counting:
        def __init__(self, handle: Any) -> None:
            self._handle = handle

        def __enter__(self) -> Counting:
            return self

        def __exit__(self, *_exc: object) -> None:
            self._handle.close()

        def seek(self, *args: int) -> int:
            return self._handle.seek(*args)

        def read(self, count: int) -> bytes:
            reads.append(count)
            return self._handle.read(count)

    own_messages.open = lambda *args, **options: Counting(real(*args, **options))  # type: ignore[attr-defined]
    try:
        assert _texts(path) == ["after"]
    finally:
        del own_messages.open  # type: ignore[attr-defined]
    assert reads == [own_messages._BLOCK_BYTES]


def test_importing_the_reader_loads_neither_the_index_nor_heavy_modules() -> None:
    code = ("import sys; from mptranscripts import own_messages_since_compaction; "
            "print([name for name in ('sqlite3', 'pydantic', 'asyncio', 'mpcore', 'mptranscripts.store') if name in sys.modules])")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, env=env)
    assert done.stdout.strip() == "[]"


def test_words_given_in_dialogs_are_the_users_too(session: Path) -> None:
    denied = {"promptSource": None, "origin": None, "message": {"role": "user", "content": []}}
    _write(
        session,
        _row("r1", "", 1, **denied, toolDenialKind="user-rejected", userFeedback="名字换一个", toolUseResult="Error: …"),
        _row("r2", "", 2, **denied, toolDenialKind="hook", userFeedback="machine text"),
        _row("r3", "", 3, **denied, toolDenialKind="user-rejected", toolUseResult="Error: …"),
        _row("r4", "", 4, **denied, toolUseResult={"questions": [{}], "answers": {"放哪？": "本地", "空": " "}}),
        _row("r5", "", 5, **denied, isSidechain=True, toolUseResult={"questions": [{}], "answers": {"q": "a"}}),
        _row("r6", "", 6, **denied, toolUseResult={"answers": {"q": "a form of another tool"}}),
    )
    assert _texts(session) == ["名字换一个", "放哪？ → 本地"]


def test_each_message_carries_the_answer_it_replies_to(session: Path) -> None:
    tool = _row("t1", "", 3, type="assistant", promptSource=None, origin=None,
                message={"role": "assistant", "content": [{"type": "tool_use", "id": "x", "name": "Bash", "input": {}}]})
    _write(session, _answer("a0", "before the window", 0), _boundary("c", 1), _row("u1", "one", 2), _answer("a1", "proposal", 3),
           tool, _row("u2", "yes", 4), _queued("q1", "and this", 5), _answer("a2", "later", 6))
    assert [(m.text, m.before) for m in own_messages_since_compaction(session)] == [
        ("one", ""), ("yes", "proposal"), ("and this", "proposal")]
