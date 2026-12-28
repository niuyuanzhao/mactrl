"""Shortening session files: nothing is lost, nothing in use changes, and lines written meanwhile arrive."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from mpclaude import session_slim
from mpclaude.session_slim import Busy, edits, main, rewrite, shorten, slim_sessions

PADDING = "x" * 400


def task(number: int, status: str = "pending", **more) -> dict:
    return {"id": str(number), "subject": f"task {number} 任务", "description": PADDING, "status": status, "blocks": [], "blockedBy": [], **more}


def reminder(uuid: str, *tasks: dict, **more) -> dict:
    return {"parentUuid": "p", "isSidechain": False, "attachment": {"type": "task_reminder", "content": list(tasks), "itemCount": len(tasks)},
            "type": "attachment", "uuid": uuid, "rendered": [{"content": PADDING}], **more}


def snapshot(message: str, **files: int) -> dict:
    return {"type": "file-history-snapshot", "messageId": message, "snapshot": {
        "messageId": message, "trackedFileBackups": {f"/{name}": {"backupFileName": f"{name}@v{version}", "version": version, "note": PADDING} for name, version in files.items()},
        "timestamp": "t"}, "isSnapshotUpdate": False}


def said(uuid: str, text: str = "hello") -> dict:
    return {"type": "user", "uuid": uuid, "message": {"role": "user", "content": text}}


def boundary(*kept: str, **more) -> dict:
    return {"type": "system", "subtype": "compact_boundary", "uuid": "b", "compactMetadata": {"preservedMessages": {"anchorUuid": "b", "uuids": list(kept)}}, **more}


def text(*records: dict | bytes) -> bytes:
    return b"".join(record if isinstance(record, bytes) else json.dumps(record, separators=(",", ":"), ensure_ascii=False).encode() + b"\n" for record in records)


OLD = (
    reminder("r1", task(1), task(2)), snapshot("m1", a=1, b=1), said("u1", '"type":"task_reminder" and "subtype":"compact_boundary"'), b"not json\n",
    reminder("r2", task(1), task(2)), snapshot("m2", a=2, b=1, c=1), reminder("r3", task(1, "completed"), task(2), task(3)),
    snapshot("m3", a=2), reminder("r4", task(2), task(3)), reminder("r5", task(2), task(3, "in_progress")), snapshot("m4", a=2),
)
LIVE = (said("k1"), reminder("r6", task(2), task(3, "in_progress")), snapshot("m5", a=2), boundary("k1"), reminder("r7", task(2), task(3)), said("u2"))


@pytest.fixture
def place(tmp_path, monkeypatch):
    """One session file, an hour old, in a projects folder of its own."""
    monkeypatch.setattr(session_slim, "MIN_SAVING", 1)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config")), monkeypatch.setenv("MPCLAUDE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(session_slim, "open_transcripts", lambda: None)
    path = tmp_path / "config" / "projects" / "p" / "session.jsonl"
    path.parent.mkdir(parents=True), (tmp_path / "state").mkdir()
    path.write_bytes(text(*OLD, *LIVE)), path.chmod(0o600)
    age(path)
    return path


def age(path: Path, seconds: float = 3600) -> None:
    os.utime(path, (time.time() - seconds, time.time() - seconds))


def run(path: Path, **options) -> list[dict]:
    return list(slim_sessions(path.parents[1], path.parents[3] / "state", **options))


def restored(lines: list[bytes]) -> list:
    """Put every list together again from the changes, the way a reader would."""
    known: dict[str, dict] = {}
    out = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            out.append(line)
            continue
        holder, field = (record.get("attachment"), "content") if record["type"] == "attachment" else (record.get("snapshot"), "trackedFileBackups")
        if holder:
            listed = {entry["id"]: entry for entry in holder[field]} if field == "content" else holder[field]
            known[field] = {**known[field], **listed} if record.pop("changesOnly", False) else listed
            holder[field] = list(known[field].values()) if field == "content" else known[field]
            record.pop("rendered", None)
        out.append(record)
    return out


def test_only_repeated_lists_before_the_live_part_get_shorter(place):
    before = place.read_bytes()
    stamp = place.stat()
    [report] = run(place)
    after = place.read_bytes()
    assert report["ended"] == "done" and report["saved"] == len(before) - len(after) > 0
    assert after.endswith(text(*LIVE)) and restored(after.splitlines(True)) == restored(before.splitlines(True))
    changed = [json.loads(new) for old, new in zip(before.splitlines(), after.splitlines(), strict=True) if old != new]
    assert [(record.get("uuid") or record["messageId"], record["changesOnly"]) for record in changed] == [("r2", True), ("m2", True), ("r3", True), ("r5", True), ("m4", True)]
    assert [entry["id"] for entry in changed[2]["attachment"]["content"]] == ["1", "3"] and changed[0]["attachment"] == {"type": "task_reminder", "content": [], "itemCount": 2}
    assert list(changed[1]["snapshot"]["trackedFileBackups"]) == ["/a", "/c"]
    assert (place.stat().st_mtime_ns, place.stat().st_mode) == (stamp.st_mtime_ns, stamp.st_mode)
    assert run(place) == [] and [entry.name for entry in place.parent.iterdir()] == [place.name]


def test_a_later_run_goes_on_from_the_shortened_lines(place):
    run(place)
    with open(place, "ab") as handle:
        handle.write(text(reminder("r8", task(2), task(3), task(4)), snapshot("m6", a=2, d=1), {**boundary("u3"), "uuid": "b2"}, said("u3")))
    age(place)
    before = place.read_bytes()
    assert run(place)[0]["ended"] == "done"
    assert restored(place.read_bytes().splitlines(True)) == restored(before.splitlines(True)) and len(place.read_bytes()) < len(before)


def test_a_task_that_left_the_list_is_noticed_after_shortened_lines():
    _, full = shorten(reminder("a", task(1), task(2)), None)
    _, known = shorten({**reminder("b", task(2, "completed")), "changesOnly": True}, full)
    assert known == {"1": task(1), "2": task(2, "completed")}
    assert shorten(reminder("c", task(2, "completed")), known) == (None, {"2": task(2, "completed")})


@pytest.mark.parametrize("records", [OLD + (said("u2"),), (*OLD, boundary("k1", isSidechain=True)), LIVE])
def test_a_session_that_was_never_compacted_is_left_alone(place, records):
    place.write_bytes(text(*records)), age(place)
    assert run(place) == [] and place.read_bytes() == text(*records)


def test_a_list_of_an_unknown_shape_is_kept(place):
    odd = ({**reminder("o1"), "attachment": {"type": "task_reminder", "content": [{"name": PADDING}]}}, {**snapshot("o2"), "snapshot": None})
    place.write_bytes(text(OLD[0], *odd, OLD[4], *LIVE)), age(place)
    before = place.read_bytes()
    assert run(place) == [] and place.read_bytes() == before


@pytest.mark.parametrize("how", ["in use", "handed over", "dry run", "disk full"])
def test_a_session_that_must_wait_is_not_touched(place, monkeypatch, how):
    before = place.read_bytes()
    if how == "in use":
        age(place, 1)
    if how == "handed over":
        record = place.parents[3] / "state" / "supervisor" / "sessions" / "x" / "session.json"
        record.parent.mkdir(parents=True), record.write_text(json.dumps({"session_id": "session", "phase": "recovering", "monitor_recovery": {"offset": 1}}))
    if how == "disk full":
        monkeypatch.setattr(session_slim.shutil, "disk_usage", lambda _path: type("Usage", (), {"free": 10})())
    [report] = run(place, dry_run=how == "dry run")
    assert report["ended"] == {"in use": "busy", "handed over": "busy"}.get(how, how) and place.read_bytes() == before


def test_a_line_written_during_the_replacement_arrives(place, monkeypatch):
    late, handles = text(said("late")), []
    replace = os.replace

    def slow_writer(source, target):  # opened the old file by name just before it was replaced, writes just after
        with open(target, "ab") as handle:
            replace(source, target)
            handle.write(late)
        handles.append(1)

    monkeypatch.setattr(session_slim.os, "replace", slow_writer)
    rewrite(place, list(edits(place)))
    assert handles and place.read_bytes().endswith(text(*LIVE) + late)


def test_a_session_that_grows_during_the_copy_is_left_for_later(place, monkeypatch):
    changes, sync = list(edits(place)), os.fsync

    def grow(handle):
        with open(place, "ab") as session:
            session.write(text(said("meanwhile")))
        sync(handle)

    monkeypatch.setattr(session_slim.os, "fsync", grow)
    with pytest.raises(Busy):
        rewrite(place, changes)
    assert place.read_bytes() == text(*OLD, *LIVE, said("meanwhile")) and [entry.name for entry in place.parent.iterdir()] == [place.name]


def test_a_run_reports_each_session_and_refreshes_the_index(place, monkeypatch, capsys):
    asked = []
    monkeypatch.setattr(session_slim, "open_transcripts", lambda: type("Index", (), {"backfill_index": lambda self, **options: asked.append(options) or {"pending": 0}})())
    listed = place.parents[2] / "tasks" / "s" / "1.json"
    listed.parent.mkdir(parents=True), listed.write_text(json.dumps(task(1, "completed"))), age(listed, 10**7)
    left = place.parent / f".{place.name}.slim"
    left.write_text("from a run that was killed")
    assert main(["--dry-run"]) == 0 and not asked
    assert main([]) == 0 and asked == [{"max_seconds": session_slim.INDEX_SECONDS}] and not left.exists()
    said_lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line.get("ended") for line in said_lines] == [None, "dry run", None, "done", None]
    assert main([]) == 0 and len(asked) == 1 and listed.exists()
