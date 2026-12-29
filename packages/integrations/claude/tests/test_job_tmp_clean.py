"""Job scratch cleanup operates on an isolated config and never follows links."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import time
from pathlib import Path

import pytest

from mpclaude import job_tmp_clean, session_slim
from mpclaude.job_tmp_clean import JOB_TMP_RETENTION_SECONDS, clean_job_tmp

JOB_ID = "acf12345"
SESSION_ID = "f12ccf77-71f1-4f39-8415-4bc7a445c8ed"
OLD = JOB_TMP_RETENTION_SECONDS + 60
PAYLOAD = b"synthetic test bytes"
LIVE_IDENTITIES = job_tmp_clean._live_identities


def age(path: Path, seconds: int = OLD) -> None:
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp), follow_symlinks=False)


@pytest.fixture
def job(tmp_path, monkeypatch):
    """A terminal job in its own Claude namespace, with a stale nested file."""
    monkeypatch.setattr(job_tmp_clean, "_live_identities", lambda _: set())
    job = tmp_path / "config" / "jobs" / JOB_ID
    scratch = job / "tmp"
    (scratch / "nested").mkdir(parents=True)
    (scratch / "nested" / "data").write_bytes(PAYLOAD)
    (job / "state.json").write_text(json.dumps({"state": "stopped", "tempo": "idle", "sessionId": SESSION_ID}))
    (job / "timeline.jsonl").write_text('{"fixture":true}\n')
    for path in (*scratch.rglob("*"), scratch, job / "state.json", job / "timeline.jsonl"):
        age(path)
    return job


def run(job, **options):
    return list(clean_job_tmp(job.parents[1], **{"handed_over": set, **options}))


def test_stale_stopped_job_keeps_tmp_inode_and_job_metadata(job):
    scratch = job / "tmp"
    scratch.chmod(0o755)
    lock = job / ".state.json.lock"
    lock.write_bytes(b"lock")
    protected = [job / "state.json", job / "timeline.jsonl", lock]
    before = [(path.stat(), path.read_bytes()) for path in protected]
    inode = scratch.stat().st_ino
    assert run(job) == [{"job_tmp": JOB_ID, "bytes": len(PAYLOAD), "ended": "done"}]
    assert not list(scratch.iterdir()) and scratch.stat().st_ino == inode
    assert stat.S_IMODE(scratch.stat().st_mode) == 0o700
    assert set(job.iterdir()) == {scratch, *protected}
    for path, (info, data) in zip(protected, before, strict=True):
        after = path.stat()
        assert (after.st_ino, after.st_mtime_ns, after.st_mode) == (info.st_ino, info.st_mtime_ns, info.st_mode)
        assert path.read_bytes() == data
    assert run(job) == []


@pytest.mark.parametrize("data", [
    None, "{", "[]", "{}", '{"state": []}', '{"state":"working"}', '{"state":"running"}',
    '{"state":"unrecognized"}', '{"state":"completed"}', '{"status":"stopped"}',
    '{"state":"stopped","status":"running"}', '{"state":"stopped","tempo":"active"}',
    '{"state":"running","state":"stopped"}', '{"state":"done","pid":"100"}',
    '{"state":"done","pid":true}', '{"state":"done","pid":-1}', '{"state":"done","sessionId": []}',
    '{"state":"done","unknown":NaN}',
])
def test_ineligible_state_is_untouched(job, data):
    path = job / "state.json"
    if data is None:
        path.unlink()
    else:
        path.write_text(data)
        age(path)
    assert run(job) == []
    assert (job / "tmp" / "nested" / "data").exists()


@pytest.mark.parametrize("phase", ["done", "failed", "stopped"])
def test_native_terminal_state_with_a_dead_pid(job, monkeypatch, phase):
    path = job / "state.json"
    path.write_text(json.dumps({"state": phase, "pid": 1234}))
    age(path)

    def exited(pid, signal):
        assert (pid, signal) == (1234, 0)
        raise ProcessLookupError

    monkeypatch.setattr(job_tmp_clean.os, "kill", exited)
    assert run(job)[0]["ended"] == "done"


@pytest.mark.parametrize("denied", [False, True])
def test_live_or_unverifiable_pid_is_skipped(job, monkeypatch, denied):
    path = job / "state.json"
    path.write_text(json.dumps({"state": "stopped", "pid": os.getpid()}))
    age(path)
    if denied:
        def deny(*_args):
            raise PermissionError
        monkeypatch.setattr(job_tmp_clean.os, "kill", deny)
    assert run(job) == []
    assert (job / "tmp" / "nested" / "data").exists()


@pytest.mark.parametrize("recent", ["state.json", "timeline.jsonl", "tmp", "tmp/nested", "tmp/nested/data"])
def test_recent_activity_in_job_skips_it(job, recent):
    age(job / recent, 10)
    assert run(job) == [] and (job / "tmp" / "nested" / "data").exists()


@pytest.mark.parametrize("name", [f"{JOB_ID}-active.jsonl", f"{SESSION_ID}.jsonl"])
def test_recent_matching_transcript_skips_job(job, name):
    transcript = job.parents[1] / "projects" / "project" / name
    transcript.parent.mkdir(parents=True)
    transcript.touch()
    assert run(job) == [] and (job / "tmp" / "nested" / "data").exists()
    age(transcript)
    assert run(job)[0]["ended"] == "done"


@pytest.mark.parametrize("identity", [JOB_ID, SESSION_ID])
def test_handover_in_progress_skips_job(job, identity):
    assert run(job, handed_over=lambda: {identity}) == []
    assert (job / "tmp" / "nested" / "data").exists()


@pytest.mark.parametrize("name", ["jobs", "job", "tmp", "state.json", "timeline.jsonl", ".state.json.lock"])
def test_symlinked_job_paths_are_not_followed(job, tmp_path, name):
    if name == ".state.json.lock":
        (job / name).touch()
    path = {"jobs": job.parent, "job": job}.get(name, job / name)
    target = tmp_path / "outside"
    is_dir = path.is_dir()
    path.rename(target)
    path.symlink_to(target, target_is_directory=is_dir)
    assert run(job) == []
    contents = {"jobs": Path(JOB_ID) / "tmp", "job": Path("tmp"), "tmp": Path()}
    if is_dir:
        assert (target / contents[name] / "nested" / "data").exists()
    else:
        assert target.is_file()


def test_stale_symlink_inside_tmp_is_unlinked_not_followed(job, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    keep = outside / "keep"
    keep.touch()  # A recent target does not make the stale symlink recent.
    link = job / "tmp" / "nested" / "link"
    link.symlink_to(outside, target_is_directory=True)
    age(link)
    age(link.parent)
    assert run(job)[0]["ended"] == "done"
    assert not list((job / "tmp").iterdir()) and keep.exists()


def test_hard_linked_tmp_entries_are_left_untouched(job, tmp_path):
    target = tmp_path / "target"
    target.touch()
    age(target)
    scratch = job / "tmp"
    link = scratch / "hardlink"
    os.link(target, link)
    age(scratch)
    assert run(job) == [] and link.exists() and target.stat().st_nlink == 2


def test_stale_fifo_inside_tmp_is_cleaned(job):
    fifo = job / "tmp" / "nested" / "stale.fifo"
    os.mkfifo(fifo)
    age(fifo)
    age(fifo.parent)
    assert run(job)[0]["ended"] == "done"
    assert not list((job / "tmp").iterdir())


def test_locked_job_is_skipped_without_changing_state(job):
    lock = job / ".state.json.lock"
    with lock.open("wb") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert run(job) == [] and (job / "tmp" / "nested" / "data").exists()


def test_walk_budget_is_fail_closed(job, monkeypatch):
    monkeypatch.setattr(job_tmp_clean, "_MAX_ENTRIES", 1)
    assert run(job) == [] and (job / "tmp" / "nested" / "data").exists()


def test_job_change_after_scan_prevents_deletion(job):
    scratch = job / "tmp"
    older = scratch / "older"
    older.touch()
    age(older)
    age(scratch)
    data = scratch / "nested" / "data"

    def writer():
        age(data, 1)
        return set()

    assert run(job, handed_over=writer) == [] and data.exists() and older.exists()


def test_dry_run_reports_bytes_without_changes(job):
    scratch = job / "tmp"
    scratch.chmod(0o755)
    assert run(job, dry_run=True) == [{"job_tmp": JOB_ID, "bytes": len(PAYLOAD), "ended": "dry_run"}]
    assert (scratch / "nested" / "data").exists() and stat.S_IMODE(scratch.stat().st_mode) == 0o755
    assert not (job / ".state.json.lock").exists()


@pytest.mark.parametrize("active", [{"pid": os.getpid()}, {"pid": "unknown"}, {"status": "busy"}])
def test_live_roster_protects_job_even_with_terminal_state_and_no_native_pid(job, monkeypatch, active):
    monkeypatch.setattr(job_tmp_clean, "_live_identities", LIVE_IDENTITIES)
    monkeypatch.setattr(job_tmp_clean.shutil, "which", lambda _: "/fixture/claude")
    monkeypatch.setattr(job_tmp_clean.ClaudeCLI, "sessions", lambda _: [
        {"id": "different", "sessionId": SESSION_ID, "state": "done", **active},
    ])
    assert run(job) == [] and (job / "tmp" / "nested" / "data").exists()


def test_unverified_roster_fails_closed(job, monkeypatch):
    def failed(_config):
        raise job_tmp_clean.SessionError("agents_output_invalid")

    monkeypatch.setattr(job_tmp_clean, "_live_identities", failed)
    assert run(job) == [] and (job / "tmp" / "nested" / "data").exists()


def test_cli_runs_both_chores_and_only_slimming_triggers_index(job, tmp_path, monkeypatch, capsys):
    config = job.parents[1]
    projects = config / "projects"
    project = projects / "p"
    project.mkdir(parents=True)
    leftover = project / ".session.jsonl.slim"
    leftover.touch()
    state = tmp_path / "state"
    monkeypatch.setattr(session_slim, "config_dir", lambda: config)
    monkeypatch.setattr(session_slim, "state_dir", lambda: state)
    calls = []

    def slim(projects_path, state_path, *, dry_run):
        calls.append((projects_path, state_path, dry_run))
        return iter([{"session": "fixture", "ended": "dry run" if dry_run else "done"}])

    class Index:
        def backfill_index(self, *, max_seconds):
            calls.append(max_seconds)
            return {"pending": 0}

    monkeypatch.setattr(session_slim, "slim_sessions", slim)
    monkeypatch.setattr(session_slim, "open_transcripts", Index)
    monkeypatch.setenv("JOB_TMP_RETENTION_SECONDS", str(OLD * 2))
    assert session_slim.main(["--dry-run"]) == 0 and leftover.exists()
    assert session_slim.main(["--dry-run", "--job-tmp-retention-seconds", "3600"]) == 0 and leftover.exists()
    assert session_slim.main(["--job-tmp-retention-seconds", "3600"]) == 0 and not leftover.exists()
    reports = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [report["ended"] for report in reports if "job_tmp" in report] == ["dry_run", "done"]
    assert calls == [(projects, state, True), (projects, state, True), (projects, state, False), session_slim.INDEX_SECONDS]
    assert not list((job / "tmp").iterdir())
