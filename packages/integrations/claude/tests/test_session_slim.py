"""Shortening session files: nothing is lost, nothing in use changes, and lines written meanwhile arrive."""

from __future__ import annotations

import base64
import json
import os
import random
import stat
import sys
import time
from pathlib import Path
from types import SimpleNamespace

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
    monkeypatch.setattr(session_slim, "open_transcripts", lambda: SimpleNamespace(
        backfill_index=lambda **options: asked.append(options) or {"pending": 0}, close=lambda: None,
    ))
    listed = place.parents[2] / "tasks" / "s" / "1.json"
    listed.parent.mkdir(parents=True), listed.write_text(json.dumps(task(1, "completed"))), age(listed, 10**7)
    left = place.parent / f".{place.name}.slim"
    left.write_text("from a run that was killed")
    assert main(["--dry-run"]) == 0 and not asked
    assert main([]) == 0 and asked == [{"max_seconds": session_slim.INDEX_SECONDS}] and not left.exists()
    said_lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line.get("ended") for line in said_lines if "apfs_compress" not in line] == [None, "dry run", None, "done", None]
    assert [line["apfs_compress"]["ended"] for line in said_lines if "apfs_compress" in line] == (
        ["dry_run", "done"] if sys.platform == "darwin" else ["unsupported", "unsupported"]
    )
    assert main([]) == 0 and len(asked) == 1 and listed.exists()


DARWIN = pytest.mark.skipif(sys.platform != "darwin", reason="Requires macOS filesystem compression")
COMPRESSIBLE = (b'{"message":"The builder is compiling project source and test fixtures."}\n' * 4096)


def attachment(projects, name="subagents/agent-fixture.jsonl", *, data=COMPRESSIBLE):
    path = projects / "project" / "session" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(0o640)
    now = time.time_ns()
    os.utime(path, ns=(now - 2 * 86400 * 10**9 + 17429, now - 2 * 86400 * 10**9 + 764230))
    return path


@pytest.fixture
def apfs(tmp_path, monkeypatch):
    projects, state = tmp_path / "projects", tmp_path / "state"
    monkeypatch.setattr(session_slim, "_live_identities", lambda _config: set())
    return projects, state


def compress(apfs, **kwargs):
    return session_slim.compress_projects(*apfs, **kwargs)


def record_compressors(monkeypatch):
    commands, run = [], session_slim._run_compressor

    def record(argv, deadline):
        commands.append(Path(argv[0]).name)
        run(argv, deadline)

    monkeypatch.setattr(session_slim, "_run_compressor", record)
    return commands


@DARWIN
@pytest.mark.parametrize("kind", ["text", "base64"])
def test_native_compression_is_lossless_and_keeps_the_exact_attachment_path(apfs, monkeypatch, kind):
    data = COMPRESSIBLE
    name = "tool-results/step/output"  # nested, extensionless tool output
    expected_commands = ["ditto"]
    if kind == "base64":
        rng = random.Random(542)
        data = b"".join(b'{"data":"' + base64.b64encode(rng.randbytes(96 * 1024)) + b'"}\n' for _ in range(40))
        name = "subagents/@agent 'test $name'.jsonl"  # tar archive syntax and shell metacharacters are literal
        expected_commands += ["bash"]
    path = attachment(apfs[0], name, data=data)
    before = path.stat()
    commands = record_compressors(monkeypatch)
    report = compress(apfs)
    after = path.stat()
    assert commands == expected_commands and report["ended"] == "done"
    assert after.st_flags & stat.UF_COMPRESSED and report["compressed"] == 1
    assert (after.st_size, after.st_mode, after.st_atime_ns, after.st_mtime_ns) == (
        before.st_size, before.st_mode, before.st_atime_ns, before.st_mtime_ns,
    )
    saving = (before.st_blocks - after.st_blocks) * 512
    assert report["saved_bytes"] == saving >= max(16384, before.st_blocks * 512 // 10)
    assert path.read_bytes() == data and set(path.parent.iterdir()) == {path}
    commands.clear()
    assert compress(apfs)["skipped_already"] == 1 and not commands
    assert path.stat().st_ino == after.st_ino
    with path.open("ab") as handle:
        handle.write(b'{"resumed":true}\n')
    assert path.read_bytes() == data + b'{"resumed":true}\n'
    assert not path.stat().st_flags & stat.UF_COMPRESSED


@DARWIN
def test_incompressible_data_keeps_original_inode(apfs):
    data = random.Random(18).randbytes(256 * 1024)
    path = attachment(apfs[0], "tool-results/opaque.png", data=data)
    before = path.stat()
    report = compress(apfs)
    assert report["skipped_incompressible"] == 1 and report["failed"] == 0
    assert path.stat().st_ino == before.st_ino and path.read_bytes() == data
    assert set(path.parent.iterdir()) == {path}


@DARWIN
def test_ineligible_and_symlinked_paths_never_reach_compressors(apfs, tmp_path, monkeypatch):
    projects, state = apfs
    recent = attachment(projects, "subagents/recent.jsonl")
    os.utime(recent, None)
    tiny = attachment(projects, "subagents/tiny.jsonl", data=b"short")
    linked = attachment(projects, "tool-results/linked")
    outside = tmp_path / "outside"
    outside.mkdir()
    hardlink = outside / "hardlink"
    hardlink.hardlink_to(linked)
    outside_file = outside / "agent-outside.jsonl"
    outside_file.write_bytes(COMPRESSIBLE)
    age(outside_file, 2 * 86400)
    symlink = linked.with_name("symlink")
    symlink.symlink_to(outside_file)
    (linked.parent / "nested-link").symlink_to(outside, target_is_directory=True)
    fifo = linked.with_name("fifo")
    os.mkfifo(fifo)
    (projects / "project" / "different-session").symlink_to(linked.parents[1], target_is_directory=True)
    (projects / "linked-project").symlink_to(linked.parents[2], target_is_directory=True)
    protected = attachment(projects, "tool-results/protected")
    status = state / "supervisor" / "sessions" / "watching" / "session.json"
    status.parent.mkdir(parents=True)
    status.write_text(json.dumps({"session_id": "session", "phase": "recovering", "monitor_recovery": {"offset": 1}}))
    inodes = {p: p.stat(follow_symlinks=False).st_ino for p in (recent, tiny, linked, hardlink, symlink, outside_file, fifo, protected)}

    def forbidden(*_args):
        pytest.fail("ineligible attachment reached the compressor")

    monkeypatch.setattr(session_slim, "_run_compressor", forbidden)
    assert compress(apfs) == {"scanned": 6, "compressed": 0, "compressed_transcripts": 0, "skipped_already": 0,
                             "skipped_cached": 0, "skipped_incompressible": 0, "busy": 2, "failed": 0, "saved_bytes": 0,
                             "ended": "done"}
    assert all(p.stat(follow_symlinks=False).st_ino == inode for p, inode in inodes.items())
    assert linked.stat().st_nlink == 2


@DARWIN
@pytest.mark.parametrize("change", ["append", "same-size", "replace", "handover"])
def test_changes_during_staging_keep_source(apfs, monkeypatch, change):
    path = attachment(apfs[0])
    before = path.stat()
    native = session_slim._run_compressor
    data = COMPRESSIBLE
    inode = before.st_ino

    def change_source(argv, deadline):
        nonlocal data, inode
        native(argv, deadline)
        if change == "append":
            data += b"resumed\n"
            with path.open("ab") as handle:
                handle.write(b"resumed\n")
        elif change == "same-size":
            data = b"X" + data[1:]
            with path.open("r+b") as handle:
                handle.write(b"X")
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        elif change == "replace":
            replacing = path.with_name("new.jsonl")
            replacing.write_bytes(data)
            inode = replacing.stat().st_ino
            os.replace(replacing, path)
        else:
            status = apfs[1] / "supervisor" / "sessions" / "watching" / "session.json"
            status.parent.mkdir(parents=True)
            status.write_text(json.dumps({"session_id": "session", "phase": "recovering", "monitor_recovery": {"offset": 1}}))

    monkeypatch.setattr(session_slim, "_run_compressor", change_source)
    report = compress(apfs)
    assert (report["busy"], report["compressed"], report["failed"]) == (1, 0, 0)
    assert path.stat().st_ino == inode and path.read_bytes() == data
    assert set(path.parent.iterdir()) == {path}


@DARWIN
def test_disk_space_and_dry_run_do_not_stage(apfs, monkeypatch):
    path = attachment(apfs[0])
    before = path.stat()
    left = path.with_name(f".{path.name}.apfs-slim")
    left.touch()
    work = path.parent / ".apfs-slim-abandoned"
    work.mkdir()
    (work / "part").touch()
    monkeypatch.setattr(session_slim.shutil, "disk_usage", lambda _path: SimpleNamespace(free=256 * 1024 * 1024 - 1))

    def forbidden(*_args):
        pytest.fail("dry run or low disk space reached the compressor")

    monkeypatch.setattr(session_slim, "_run_compressor", forbidden)
    dry = compress(apfs, dry_run=True)
    assert dry["ended"] == "dry_run" and dry["scanned"] == 1 and left.exists() and work.exists()
    assert compress(apfs)["compressed"] == 0
    assert set(path.parent.iterdir()) == {path} and path.stat() == before


@DARWIN
@pytest.mark.parametrize("bad_stage", ["too-small", "wrong-bytes", "too-little-saving", "missing", "failed"])
def test_failed_or_insufficient_stage_does_not_replace(apfs, monkeypatch, bad_stage):
    path = attachment(apfs[0])
    before = path.stat()
    native = session_slim.run_argv

    def stage(argv, **kwargs):
        draft = Path(argv[-1])
        if bad_stage in ("too-small", "wrong-bytes"):
            other = path.with_name("other")
            other.write_bytes(COMPRESSIBLE[:80000] if bad_stage == "too-small" else b"Y" * before.st_size)
            argv[-2] = str(other)
            try:
                return native(argv, **kwargs)
            finally:
                other.unlink()
        if bad_stage == "too-little-saving":
            shutil = session_slim.shutil
            shutil.copyfile(path, draft)
            os.chflags(draft, stat.UF_COMPRESSED)
            return SimpleNamespace(timed_out=False, returncode=0)
        if bad_stage == "failed":
            draft.write_bytes(b"incomplete")
        return SimpleNamespace(timed_out=False, returncode=1 if bad_stage == "failed" else 0, stderr=b"test failure")

    monkeypatch.setattr(session_slim, "run_argv", stage)
    report = compress(apfs)
    assert report["failed"] == int(bad_stage != "too-little-saving")
    assert report["skipped_incompressible"] == int(bad_stage == "too-little-saving")
    assert report["compressed"] == 0 and report["saved_bytes"] == 0
    assert path.stat().st_ino == before.st_ino and path.read_bytes() == COMPRESSIBLE
    assert set(path.parent.iterdir()) == {path}


@DARWIN
@pytest.mark.parametrize("which", ["producer", "consumer"])
def test_tar_pipeline_requires_both_processes_to_succeed(apfs, monkeypatch, which):
    # A random .jsonl of at least 4 MiB takes the tar fallback when ditto cannot compress it.
    path = attachment(apfs[0], data=random.Random(19).randbytes(4 * 1024 * 1024))
    before = path.stat()
    command = session_slim._TAR_PIPE
    # The producer may write the entire archive and still fail; a good extracted file cannot excuse it.
    if which == "producer":
        command = "( " + command.replace(" | ", "; exit 7 ) | ", 1)
    else:
        command += "; exit 7"
    monkeypatch.setattr(session_slim, "_TAR_PIPE", command)
    commands = record_compressors(monkeypatch)
    report = compress(apfs)
    assert commands == ["ditto", "bash"] and report["failed"] == 1 and report["compressed"] == 0
    assert path.stat().st_ino == before.st_ino and set(path.parent.iterdir()) == {path}


@DARWIN
def test_sweep_passes_a_bounded_timeout_and_stops_on_expiry(apfs, monkeypatch):
    path = attachment(apfs[0])
    attachment(apfs[0], "tool-results/output")
    called = []

    def expire(argv, *, timeout, **kwargs):
        called.append(timeout)
        Path(argv[-1]).touch()
        return SimpleNamespace(timed_out=True)

    monkeypatch.setattr(session_slim, "run_argv", expire)
    report = compress(apfs, max_seconds=2)
    assert len(called) == 1 and 0 < called[0] <= 2
    assert (report["ended"], report["scanned"], report["failed"]) == ("budget", 1, 0)
    assert set(path.parent.iterdir()) == {path}


def test_non_darwin_and_nonpositive_min_age_are_noops(apfs, monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail("disabled APFS sweep accessed the filesystem")

    monkeypatch.setattr(session_slim.os, "fwalk", forbidden)
    monkeypatch.setattr(session_slim.sys, "platform", "linux")
    assert compress(apfs)["ended"] == "unsupported"
    monkeypatch.setattr(session_slim.sys, "platform", "darwin")
    assert compress(apfs, min_age_seconds=0)["ended"] == "disabled"


@DARWIN
def test_cli_apfs_options_and_single_summary(place, capsys):
    path = attachment(place.parents[1], "tool-results/file")
    age(path, 7200)
    before = path.stat()
    assert main(["--dry-run", "--compress-min-age-seconds", "3600", "--compress-max-seconds", "0"]) == 0
    reports = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    [report] = [line["apfs_compress"] for line in reports if "apfs_compress" in line]
    assert (report["ended"], report["scanned"], report["compressed"], report["busy"]) == ("dry_run", 1, 0, 0)
    assert path.stat() == before
    assert main(["--compress-min-age-seconds", "3600", "--compress-max-seconds", "0"]) == 0
    assert path.stat().st_flags & stat.UF_COMPRESSED
    with pytest.raises(SystemExit, match="2"):
        main(["--compress-max-seconds", "-1"])
    assert "compression time limit must be non-negative" in capsys.readouterr().err


SID = "d90cbe7e-60bd-421b-ad2f-e72c5f796062"


def quiet_file(path: Path, seconds: int, data: bytes = COMPRESSIBLE) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(0o640)
    age(path, seconds)
    return path


def live_registration(config: Path, sid: str, pid: int) -> Path:
    record = config / "sessions" / f"{pid}.json"
    record.parent.mkdir(exist_ok=True)
    record.write_text(json.dumps({"pid": pid, "sessionId": sid}))
    return record


@DARWIN
def test_incompressible_cache_survives_restart_and_invalidates_on_ctime_and_policy(apfs, monkeypatch):
    projects, state = apfs
    path = attachment(projects, "tool-results/opaque.bin", data=random.Random(376).randbytes(64 * 1024))
    before = path.stat()
    cache_path = state / "apfs-skip.json"
    commands = record_compressors(monkeypatch)
    assert compress(apfs)["skipped_incompressible"] == 1 and commands == ["ditto"]
    assert stat.S_IMODE(cache_path.stat().st_mode) == 0o600
    [identity] = json.loads(cache_path.read_text()).values()
    assert identity == [before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns,
                        session_slim._APFS_POLICY_VERSION]
    stamp = cache_path.stat()
    commands.clear()
    assert compress(apfs)["skipped_cached"] == 1 and not commands
    assert cache_path.stat().st_mtime_ns == stamp.st_mtime_ns
    monkeypatch.setattr(session_slim, "_APFS_POLICY_VERSION", session_slim._APFS_POLICY_VERSION + 1)
    assert compress(apfs)["skipped_incompressible"] == 1 and commands == ["ditto"]
    path.write_bytes(b"abcd" * (before.st_size // 4))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert (path.stat().st_ino, path.stat().st_size, path.stat().st_mtime_ns) == (before.st_ino, before.st_size, before.st_mtime_ns)
    assert compress(apfs)["compressed"] == 1 and commands == ["ditto", "ditto"]
    assert json.loads(cache_path.read_text()) == {}


@DARWIN
def test_cache_prunes_only_after_a_complete_writable_sweep(apfs, monkeypatch):
    projects, state = apfs
    path = attachment(projects, "tool-results/opaque.bin", data=random.Random(51).randbytes(64 * 1024))
    assert compress(apfs)["skipped_incompressible"] == 1
    cache_path = state / "apfs-skip.json"
    cached = cache_path.read_bytes()
    path.unlink()
    assert compress(apfs, dry_run=True)["ended"] == "dry_run" and cache_path.read_bytes() == cached
    with monkeypatch.context() as patch:
        def expired(_deadline):
            raise session_slim._CompressionBudgetExpired

        patch.setattr(session_slim, "_compression_time_left", expired)
        assert compress(apfs)["ended"] == "budget" and cache_path.read_bytes() == cached
    assert compress(apfs)["ended"] == "done" and json.loads(cache_path.read_text()) == {}


@DARWIN
@pytest.mark.parametrize("size,min_saving", [(32 * 1024, 8 * 1024), (64 * 1024, 16 * 1024)])
def test_file_history_lower_threshold_preserves_bytes_and_metadata(apfs, size, min_saving):
    config = apfs[0].parent
    data = (b"saved file content\n" * size)[:size]
    saved = quiet_file(config / "file-history" / SID / "5678@v7", 2000, data)
    age(saved, 1900)  # Creation predates mtime: native ditto/tar alone do not preserve this.
    before = saved.stat()
    report = compress(apfs)
    after = saved.stat()
    assert report["compressed"] == 1 and after.st_flags & stat.UF_COMPRESSED
    assert report["saved_bytes"] == (before.st_blocks - after.st_blocks) * 512 >= min_saving
    assert report["saved_bytes"] * 10 >= before.st_blocks * 512
    assert (after.st_mode, after.st_atime_ns, after.st_mtime_ns, after.st_birthtime) == (
        before.st_mode, before.st_atime_ns, before.st_mtime_ns, before.st_birthtime,
    )
    assert saved.read_bytes() == data and set(saved.parent.iterdir()) == {saved}


@DARWIN
def test_per_kind_ages_hardlinks_and_noncanonical_paths(apfs):
    projects, _ = apfs
    history = projects.parent / "file-history" / SID
    tool = quiet_file(projects / "project" / SID / "tool-results" / "nested" / "output", 1900)
    subagent = quiet_file(projects / "project" / SID / "subagents" / "agent.jsonl", 7190)
    transcript = quiet_file(projects / "project" / f"{SID}.jsonl", 86390)
    other = quiet_file(projects / "project" / "not-a-uuid.jsonl", 90000)
    fresh = quiet_file(history / "new@v1", 1790)
    link = quiet_file(history / "linked@v2", 1900)
    (projects.parent / "linked").hardlink_to(link)
    nested = quiet_file(history / "nested" / "backups@v3", 2000)
    before = {p: p.stat().st_ino for p in (subagent, transcript, other, fresh, link, nested)}
    report = compress(apfs)
    assert report["compressed"] == 1 and tool.stat().st_flags & stat.UF_COMPRESSED
    assert report["busy"] == 3 and before == {path: path.stat().st_ino for path in before}
    age(subagent, 7300)
    age(transcript, 87000)
    report = compress(apfs)
    assert (report["compressed"], report["compressed_transcripts"]) == (2, 1)
    for path in (subagent, transcript):
        assert path.stat().st_ino != before[path] and path.read_bytes() == COMPRESSIBLE


@DARWIN
@pytest.mark.parametrize("protection", ["roster", "pid", "handover", "roster-error", "pid-error", "handover-error"])
def test_sensitive_apfs_paths_require_verified_inactive_parent(apfs, monkeypatch, protection):
    projects, state = apfs
    config = projects.parent
    # disjoint trees, so a wrong session ID in any one scanner fails this test
    transcript = quiet_file(projects / "p" / f"{SID}.jsonl", 87000)
    history = quiet_file(config / "file-history" / SID / "1234@v2", 1900)
    agent = quiet_file(projects / "p" / SID / "subagents" / "agent-a.jsonl", 7300)
    watched = state / "supervisor" / "sessions" / "generation" / "job.json"
    if protection == "roster":
        monkeypatch.setattr(session_slim, "_live_identities", lambda _config: {SID})
    elif protection == "roster-error":
        def broken(_config):
            raise session_slim.SessionError("agents_output_invalid")

        monkeypatch.setattr(session_slim, "_live_identities", broken)
    elif protection.startswith("pid"):
        record = live_registration(config, SID, os.getpid())
        if protection == "pid-error":
            record.write_text('{"pid": true}')
    else:
        watched.parent.mkdir(parents=True)
        watched.write_text("{" if protection.endswith("error") else json.dumps({
            "session_id": SID, "phase": "recovering", "monitor_recovery": {"offset": 42},
        }))
    old = [p.stat().st_ino for p in (transcript, history, agent)]
    assert compress(apfs)["busy"] == 3
    assert [p.stat().st_ino for p in (transcript, history, agent)] == old


@DARWIN
@pytest.mark.parametrize("becomes_live", ["roster", "pid"])
def test_top_level_rechecks_active_sources_after_native_copy(apfs, monkeypatch, becomes_live):
    projects, _ = apfs
    path = quiet_file(projects / "p" / f"{SID}.jsonl", 87000)
    inode = path.stat().st_ino
    native = session_slim._run_compressor

    def resume(argv, deadline):
        native(argv, deadline)
        if becomes_live == "roster":
            monkeypatch.setattr(session_slim, "_live_identities", lambda _config: {SID})
        else:
            live_registration(projects.parent, SID, os.getpid())

    monkeypatch.setattr(session_slim, "_run_compressor", resume)
    report = compress(apfs)
    assert (report["busy"], report["compressed"], report["failed"]) == (1, 0, 0)
    assert path.stat().st_ino == inode and path.read_bytes() == COMPRESSIBLE


@DARWIN
def test_top_level_inode_changes_preserve_index_cursors_with_or_without_notification(apfs, monkeypatch):
    from mptranscripts.sessions import SessionLocator
    from mptranscripts.store import TranscriptStore

    projects, state = apfs
    paths = [quiet_file(projects / "p" / f"{sid}.jsonl", 87000,
                        text({**said("u1", "text " * 20000), "sessionId": sid}))
             for sid in (SID, "d90cbe7e-60bd-421b-ad2f-e72c5f796063")]
    state.mkdir()
    index = TranscriptStore(state / "index.db", projects, locator=SessionLocator(projects))
    try:
        assert index.backfill_index()["indexed"] == 2
        monkeypatch.setattr(session_slim, "_APFS_TRANSCRIPT_LIMIT", 1)
        synced = []
        assert compress(apfs, on_transcript_replaced=lambda *args: synced.append(index.sync_replaced_session(*args)))[
            "compressed_transcripts"
        ] == 1
        assert synced == [2] and index.backfill_index()["indexed"] == 0
        assert compress(apfs)["compressed_transcripts"] == 1
        # Another process may observe the replacement before its cursors have been explicitly rebound.
        assert index.backfill_index() == {"indexed": 1, "failed": 0, "bytes": 0, "pending": 0}
        for path in paths:
            assert path.stat().st_flags & stat.UF_COMPRESSED
            turn, = index.get_turns(path.stem, turn_id="u1")
            assert turn.verified and turn.text == "text " * 20000
    finally:
        index.close()


def test_structural_rewrite_with_preserved_mtime_resets_the_index(place):
    from mptranscripts.store import TranscriptStore

    index = TranscriptStore(place.parents[3] / "index.db", place.parent)
    try:
        assert index.refresh("session", path=place)
        original = place.stat()
        rewrite(place, list(edits(place)))
        assert place.stat().st_mtime_ns == original.st_mtime_ns
        assert index.index_session("session", place).reset
        turn, = index.get_turns("session", turn_id="u2")
        assert turn.text == "hello"
    finally:
        index.close()


def test_scheduled_apfs_every_two_hours_and_full_work_every_six(place, monkeypatch):
    now = 100_000
    calls = []
    monkeypatch.setattr(session_slim.time, "time", lambda: now)
    monkeypatch.setattr(session_slim, "slim_sessions", lambda *_a, **_kw: calls.append("slim") or [{"ended": "done"}])
    monkeypatch.setattr(session_slim, "clean_job_tmp", lambda *_a, **_kw: calls.append("jobs") or [])
    monkeypatch.setattr(session_slim, "open_transcripts", lambda: SimpleNamespace(
        sync_replaced_session=lambda *_args: calls.append("sync"),
        backfill_index=lambda **_kw: calls.append("index"), close=lambda: None,
    ))

    def compress_on_second_sweep(*_args, on_transcript_replaced, **_kwargs):
        calls.append("apfs")
        changed = now == 107_200
        if changed:
            on_transcript_replaced(place, place.stat(), place.stat())
        return {"failed": 0, "compressed_transcripts": int(changed)}

    monkeypatch.setattr(session_slim, "compress_projects", compress_on_second_sweep)
    marker = place.parents[3] / "state" / "session-slim-cadence.json"
    assert main(["--scheduled", "--dry-run"]) == 0 and not marker.exists()
    calls.clear()
    full = ["slim", "jobs", "apfs", "index"]
    for delta, expected in [(0, full), (7200, ["apfs", "sync", "index"]), (14400, ["apfs"]), (21600, full)]:
        now = 100_000 + delta
        assert main(["--scheduled"]) == 0 and calls == expected
        calls.clear()
    assert json.loads(marker.read_text()) == {"last_full_run_at": now}
    assert main([]) == 0 and calls == full
