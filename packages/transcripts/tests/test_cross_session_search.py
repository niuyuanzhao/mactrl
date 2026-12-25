"""Search over the messages of every session, and the bounded backfill that feeds it."""

from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from mptranscripts import SessionLocator, TranscriptHit, TranscriptStore
from mptranscripts import store as store_module
from mptranscripts import tail as tail_module
from mptranscripts.sessions import encode_project_dir

S1 = "aaaaaaaa-bbbb-4ccc-8ddd-000000000001"
S2 = "aaaaaaaa-bbbb-4ccc-8ddd-000000000002"
S3 = "aaaaaaaa-bbbb-4ccc-8ddd-000000000003"
S4 = "aaaaaaaa-bbbb-4ccc-8ddd-000000000004"
_EPOCH = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)


def _row(sid: str, uid: str, text: Any, hours: float = 0.0, *, role: str = "user", **fields: Any) -> dict[str, Any]:
    """A typed user prompt (or an assistant turn) ``hours`` after the epoch; ``fields`` override or add keys."""
    stamp = (_EPOCH + timedelta(hours=hours)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    source = {"promptSource": "typed", "origin": {"kind": "human"}} if role == "user" else {}
    row = {"type": role, "uuid": uid, "sessionId": sid, "timestamp": stamp,
           "message": {"role": role, "content": text}, **source, **fields}
    return {key: value for key, value in row.items() if value is not None}


def _queued(sid: str, uid: str, text: Any, hours: float = 0.0, *, row: dict[str, Any] | None = None,
            **fields: Any) -> dict[str, Any]:
    """A prompt sent while Claude was working; ``fields`` change its attachment and ``row`` the row around it."""
    attachment = {"type": "queued_command", "prompt": text, "commandMode": "prompt", "origin": {"kind": "human"},
                  "humanTurn": True, **fields}
    attachment = {key: value for key, value in attachment.items() if value is not None}
    base = _row(sid, uid, "", hours, type="attachment", message=None, promptSource=None, origin=None)
    return {**base, "attachment": attachment, **(row or {})}


class _Home:
    """A synthetic projects root plus stores opened on one index database."""

    def __init__(self, root: Path) -> None:
        self.projects = root / "claude" / "projects"
        self.db = root / "index.sqlite3"
        self.assets = root / "assets"
        self.assets.mkdir()
        self._open: list[TranscriptStore] = []

    def write(self, project: str, sid: str, *rows: dict[str, Any], mode: str = "a") -> Path:
        path = self.projects / project / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open(mode, encoding="utf-8") as handle:
            handle.writelines(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in rows)
        return path

    def store(self, **locator: Any) -> TranscriptStore:
        store = TranscriptStore(self.db, self.assets, locator=SessionLocator(self.projects, **locator))
        self._open.append(store)
        return store

    def close(self) -> None:
        for store in self._open:
            store.close()


@pytest.fixture
def home(tmp_path: Path):
    value = _Home(tmp_path.resolve())
    yield value
    value.close()


def _ids(hits: tuple[TranscriptHit, ...]) -> list[str]:
    return [hit.turn_id for hit in hits]


def test_every_term_must_occur_as_a_literal_ascii_case_insensitive_substring(home: _Home) -> None:
    home.write(
        "-work-alpha", S1,
        _row(S1, "cjk", "这里需要减量处理", 1),
        _row(S1, "both", "Reduce the BATCH size, then retry", 2),
        _row(S1, "one", "Reduce the noise", 3),
        _row(S1, "percent", "use 50% here", 4),
        _row(S1, "number", "use 5012 here", 5),
        _row(S1, "under", r"see a_b and c:\dir", 6),
        _row(S1, "plain", "see axb and c:dir", 7),
    )
    store = home.store()
    assert store.backfill_index()["pending"] == 0
    # The FTS tokenizer keeps a CJK run as one token, so it cannot find a word inside it.
    assert store.search_turns(S1, "减量") == ()
    assert _ids(store.search_messages("减量")) == ["cjk"]
    assert _ids(store.search_messages("batch  reduce")) == ["both"]
    assert _ids(store.search_messages("REDUCE")) == ["one", "both"]
    assert _ids(store.search_messages("50%")) == ["percent"]
    assert _ids(store.search_messages("a_b")) == ["under"]
    assert _ids(store.search_messages("c:\\d")) == ["under"]
    assert store.search_messages("reduce absent") == ()
    for blank in ("", " \n", "a\0b", "\ud800"):
        assert store.search_messages(blank) == ()


def test_default_scope_is_only_what_the_user_wrote(home: _Home) -> None:
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}}
    home.write(
        "-work-alpha", S1,
        _row(S1, "typed", "needle", 1),
        _row(S1, "queued", "needle", 2, promptSource="queued"),
        _row(S1, "no-origin", "needle", 3, origin=None),
        _row(S1, "with-image", [image, {"type": "text", "text": "needle"}], 4),
        _row(S1, "accepted", "needle", 5, promptSource="suggestion_accepted"),
        _row(S1, "system", "needle", 6, promptSource="system", origin={"kind": "task-notification"}),
        _row(S1, "sdk", "needle", 7, promptSource="sdk"),
        # Without promptSource nothing proves authorship, whether the row looks human or not.
        _row(S1, "unknown", "needle", 8, promptSource=None, origin=None),
        _row(S1, "unknown-human", "needle", 9, promptSource=None),
        _row(S1, "compact", "needle", 10, promptSource=None, origin=None, isCompactSummary=True),
        _row(S1, "typed-compact", "needle", 11, isCompactSummary=True),
        _row(S1, "typed-meta", "needle", 12, isMeta=True),
        _row(S1, "typed-peer", "needle", 13, origin={"kind": "peer"}),
        _row(S1, "malformed", "needle", 14, promptSource=["typed"]),
        _row(S1, "answer", [{"type": "text", "text": "needle"}], 15, role="assistant"),
    )
    store = home.store()
    store.backfill_index()
    own = ["accepted", "with-image", "no-origin", "queued", "typed"]
    hits = store.search_messages("needle")
    assert _ids(hits) == own and all(hit.own and hit.role == "user" for hit in hits)
    everything = store.search_messages("needle", own_only=False)
    assert len(everything) == 15 and everything[0].role == "assistant" and not everything[0].own
    assert [hit.turn_id for hit in everything if hit.own] == own


def test_hits_are_newest_first_across_sessions_with_limit_project_and_since(home: _Home) -> None:
    home.write("-work-alpha", S1, *(_row(S1, f"a{n}", f"needle {n}", n) for n in (0, 100, 200)))
    home.write("-work-beta", S2, *(_row(S2, f"b{n}", f"needle {n}", n) for n in (50, 150, 250)))
    # Rows out of time order by less than a day: the newest message is not the last row of its file.
    home.write("-work-beta", S2, _row(S2, "b230", "needle", 230), _row(S2, "b238", "needle", 238))
    store = home.store()
    store.backfill_index()
    assert _ids(store.search_messages("needle")) == ["b250", "b238", "b230", "a200", "b150", "a100", "b50", "a0"]
    assert _ids(store.search_messages("needle", limit=1)) == ["b250"]
    assert _ids(store.search_messages("needle", limit=3)) == ["b250", "b238", "b230"]
    assert _ids(store.search_messages("needle", project="-work-alpha")) == ["a200", "a100", "a0"]
    assert store.search_messages("needle", project="-work") == ()
    since = _EPOCH + timedelta(hours=240)
    assert _ids(store.search_messages("needle", since=since)) == ["b250"]
    assert _ids(store.search_messages("needle", since=since.isoformat())) == ["b250"]
    assert _ids(store.search_messages("needle", since=date(2026, 1, 7))) == ["b250", "b238", "b230", "a200", "b150"]
    assert _ids(store.search_messages("needle", since="2026-01-07")) == ["b250", "b238", "b230", "a200", "b150"]
    with pytest.raises(ValueError, match="since"):
        store.search_messages("needle", since="last week")
    with pytest.raises(ValueError):
        store.search_messages("needle", limit=0)


def test_a_hit_carries_its_place_and_leads_to_its_neighbours(home: _Home) -> None:
    home.write(
        "-work-alpha", S1,
        _row(S1, "q1", "first question", 1),
        _row(S1, "r1", [{"type": "text", "text": "first answer"}], 2, role="assistant"),
        _row(S1, "tool", [{"type": "tool_result", "tool_use_id": "t", "content": "no text turn"}], 3),
        _row(S1, "q2", "before " * 60 + "the\n  NEEDLE sits here " + "after " * 60, 4),
        _row(S1, "r2", [{"type": "text", "text": "second answer"}], 5, role="assistant"),
    )
    store = home.store()
    store.backfill_index()
    (hit,) = store.search_messages("needle")
    assert (hit.session_id, hit.project, hit.role, hit.own) == (S1, "-work-alpha", "user", True)
    assert hit.timestamp == "2026-01-01T16:00:00.000Z" and hit.position == 2
    assert "the NEEDLE sits here" in hit.snippet and len(hit.snippet) <= 242
    assert hit.snippet.startswith("…") and hit.snippet.endswith("…")
    around = store.get_turns(hit.session_id, offset=hit.position - 1, limit=3)
    assert [turn.turn_id for turn in around] == ["r1", "q2", "r2"]
    assert store.search_messages("first question")[0].snippet == "first question"


def test_a_message_copied_into_a_forked_session_is_returned_once(home: _Home) -> None:
    home.write("-work-alpha", S1, _row(S1, "shared", "needle", 1), _row(S1, "left", "needle", 2))
    home.write("-work-alpha", S2, _row(S2, "shared", "needle", 1), _row(S2, "right", "needle", 3))
    store = home.store()
    store.backfill_index()
    assert _ids(store.search_messages("needle")) == ["right", "left", "shared"]
    assert _ids(store.search_messages("needle", limit=3)) == ["right", "left", "shared"]


def test_search_reads_only_the_matching_rows(home: _Home, monkeypatch: pytest.MonkeyPatch) -> None:
    filler = [_row(S1, f"f{n}", [{"type": "text", "text": "x" * 50_000}], n / 100, role="assistant") for n in range(40)]
    old = [_row(S1, f"old{n}", "needle", n / 100) for n in range(50)]
    path = home.write("-work-alpha", S1, *old, *filler, _row(S1, "hit", "needle", 500))
    store = home.store()
    store.backfill_index()
    original, read = os.pread, []

    def observe(fd: int, count: int, offset: int) -> bytes:
        read.append(count)
        return original(fd, count, offset)

    monkeypatch.setattr(os, "pread", observe)
    assert _ids(store.search_messages("needle", limit=1)) == ["hit"]
    # The hit, plus the first row beyond the disorder allowance that ends the walk.
    assert len(read) == 2 and sum(read) < 1000 < path.stat().st_size


def test_replaced_or_deleted_session_files_give_no_stale_hits(home: _Home) -> None:
    path = home.write("-work-alpha", S1, _row(S1, "old", "needle old", 1))
    gone = home.write("-work-alpha", S2, _row(S2, "gone", "needle gone", 2))
    kept = home.write("-work-alpha", S3, _row(S3, "kept", "needle kept", 3))
    store = home.store()
    store.backfill_index()
    home.write("-work-alpha", S1, _row(S1, "new", "needle new", 4), mode="w")
    gone.unlink()
    assert _ids(store.search_messages("needle")) == ["kept"]
    home.write("-work-alpha", S1, _row(S1, "more", "needle more", 5))
    assert store.backfill_index()["indexed"] == 1
    assert _ids(store.search_messages("needle")) == ["more", "new", "kept"]
    assert path.exists() and kept.exists()


def test_scratch_and_explainer_projects_stay_out_even_when_already_indexed(home: _Home) -> None:
    excluded = "/work/hidden"
    paths = {
        S1: home.write("-work-alpha", S1, _row(S1, "normal", "needle", 1)),
        S2: home.write("-private-tmp-run", S2, _row(S2, "scratch", "needle", 2)),
        S3: home.write("-work-cache-explain-cwd", S3, _row(S3, "explainer", "needle", 3)),
        S4: home.write(encode_project_dir(excluded), S4, _row(S4, "excluded", "needle", 4)),
    }
    # A project that merely has "private" in its name is an ordinary project.
    named = "aaaaaaaa-bbbb-4ccc-8ddd-000000000005"
    home.write("-work-config-private", named, _row(named, "named", "needle", 5))
    store = home.store(excluded_cwds={excluded})
    assert store.backfill_index() == {
        "indexed": 2, "failed": 0, "pending": 0,
        "bytes": 2 * sum(p.stat().st_size for p in (paths[S1], home.projects / "-work-config-private" / f"{named}.jsonl")),
    }
    assert store.tail_session(S2) is None
    for sid, path in paths.items():
        store.index_session(sid, path)
    assert _ids(store.search_messages("needle")) == ["named", "normal"]
    assert store.search_messages("needle", project="-private-tmp-run") == ()


def test_backfill_is_bounded_and_resumes_mid_file_after_a_restart(home: _Home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store_module, "_REFRESH_BYTES", 4096)
    big = home.write("-work-alpha", S1, *(_row(S1, f"u{n}", f"needle {n} " + "x" * 200, n) for n in range(60)))
    small = home.write("-work-beta", S2, _row(S2, "small", "needle small", 1000))
    os.utime(small, (1, 1))  # Oldest file, so it comes last.
    total = big.stat().st_size + small.stat().st_size
    assert home.store().backfill_index(max_seconds=0) == {"indexed": 0, "failed": 0, "bytes": 0, "pending": 2}

    calls = []
    while not calls or calls[-1]["pending"]:
        store = home.store()  # A new process sees only what was committed.
        calls.append(store.backfill_index(max_bytes=8000))
        assert 0 < calls[-1]["bytes"] < 8000 + 4096
        seen = [hit.turn_id for hit in store.search_messages("needle", limit=200, project="-work-alpha")]
        assert seen == [f"u{n}" for n in reversed(range(len(seen)))]
    assert len(calls) >= 3 and calls[0]["indexed"] == 0
    # Each of the two passes read every byte exactly once.
    assert sum(call["bytes"] for call in calls) == 2 * total and sum(call["indexed"] for call in calls) == 2
    assert len(store.search_messages("needle", limit=200)) == 61
    assert store.backfill_index() == {"indexed": 0, "failed": 0, "bytes": 0, "pending": 0}

    added = home.write("-work-beta", S2, _row(S2, "added", "needle added", 1001)).stat().st_size
    assert store.backfill_index()["bytes"] == 2 * (added - (total - big.stat().st_size))
    assert _ids(store.search_messages("needle", limit=2)) == ["added", "small"]


def test_backfill_stops_mid_file_when_its_time_is_up(home: _Home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store_module, "_REFRESH_BYTES", 4096)
    path = home.write("-work-alpha", S1, *(_row(S1, f"u{n}", f"needle {n} " + "x" * 200, n) for n in range(60)))
    store = home.store()
    assert path.stat().st_size > 5 * 4096
    ticks = iter(range(100))
    monkeypatch.setattr(store_module, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    first = store.backfill_index(max_seconds=3)
    assert first["pending"] == 1 and first["indexed"] == 0 and 0 < first["bytes"] <= 2 * 4096
    second = store.backfill_index(max_seconds=90)
    assert second["pending"] == 0 and first["bytes"] + second["bytes"] == 2 * path.stat().st_size


def test_backfill_settles_on_unfinished_lines_and_counts_unreadable_files(
    home: _Home, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = home.write("-work-alpha", S1, _row(S1, "done", "needle", 1))
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(_row(S1, "torn", "needle torn", 2))[:-1])
    broken = home.write("-work-alpha", S2, _row(S2, "broken", "needle", 3))
    original = store_module._scan_jsonl

    def scan(source: str, **options: Any) -> Any:
        if source == str(broken):
            raise PermissionError("unreadable")
        return original(source, **options)

    monkeypatch.setattr(store_module, "_scan_jsonl", scan)
    store = home.store()
    result = store.backfill_index()
    assert (result["indexed"], result["failed"], result["pending"]) == (1, 1, 0)
    assert _ids(store.search_messages("needle")) == ["done"]
    with path.open("a", encoding="utf-8") as handle:
        handle.write("}\n")
    monkeypatch.undo()
    assert store.backfill_index()["indexed"] == 2
    assert _ids(store.search_messages("needle")) == ["broken", "torn", "done"]


def test_no_transaction_is_open_while_session_files_are_read(home: _Home, monkeypatch: pytest.MonkeyPatch) -> None:
    """The workspace server writes the same database: a reader or backfill must never make it wait on file I/O."""
    monkeypatch.setattr(store_module, "_REFRESH_BYTES", 4096)
    home.write("-work-alpha", S1, *(_row(S1, f"u{n}", f"needle {n} " + "x" * 200, n) for n in range(39)))
    home.write("-work-alpha", S1, _queued(S1, "queued", "needle queued", 39))
    store = home.store()
    original, writes = os.pread, []
    with closing(sqlite3.connect(home.db, timeout=0, isolation_level=None)) as server:
        server.execute("CREATE TABLE server_rows (n INTEGER)")

        def observe(fd: int, count: int, offset: int) -> bytes:
            server.execute("BEGIN IMMEDIATE")
            server.execute("INSERT INTO server_rows VALUES (1)")
            server.execute("COMMIT")
            # A truncating checkpoint reports busy while any other connection still holds a read snapshot.
            writes.append(server.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0])
            return original(fd, count, offset)

        monkeypatch.setattr(os, "pread", observe)
        assert store.backfill_index()["indexed"] == 1
        after_backfill = len(writes)
        assert len(store.search_messages("needle", limit=40)) == 40
    assert after_backfill >= 6 and len(writes) >= after_backfill + 40 and not any(writes)


def test_two_stores_backfilling_together_agree_and_wait_for_each_other(home: _Home, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(store_module, "_REFRESH_BYTES", 2048)
    for sid in (S1, S2, S3, S4):
        home.write("-work-alpha", sid, *(
            row for n in range(80)
            for row in (_row(sid, f"{sid[-1]}-{n}", f"needle {n}", n), _queued(sid, f"{sid[-1]}-q{n}", f"queued {n}", n))
        ))
    stores = [home.store(), home.store()]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result() for future in [pool.submit(store.backfill_index) for store in stores]]
    assert all(result["failed"] == 0 for result in results)
    assert stores[0].backfill_index()["pending"] == 0
    for sid in (S1, S2, S3, S4):
        assert [turn.turn_id for turn in stores[0].get_turns(sid, limit=200)] == [f"{sid[-1]}-{n}" for n in range(80)]
    with closing(sqlite3.connect(home.db)) as conn:
        assert conn.execute("SELECT count(*), sum(ambiguous) FROM seen_turns").fetchone() == (640, 0)
        assert conn.execute("SELECT count(*) FROM queued_prompts").fetchone() == (320,)


def test_store_without_a_locator_searches_registered_sources_only(home: _Home) -> None:
    path = home.write("-work-alpha", S1, _row(S1, "only", "needle", 1))
    store = TranscriptStore(home.db, home.assets)
    try:
        assert store.backfill_index() == {"indexed": 0, "failed": 0, "bytes": 0, "pending": 0}
        store.index_session(S1, path)
        assert _ids(store.search_messages("needle")) == ["only"]
    finally:
        store.close()


def test_prompts_sent_while_claude_was_working_are_the_users_words(home: _Home) -> None:
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}}
    home.write(
        "-work-alpha", S1,
        _queued(S1, "human", "needle", 1),
        _queued(S1, "older-human", "needle old form", 2, humanTurn=None),
        _queued(S1, "with-image", [image, {"type": "text", "text": "needle and image"}], 3),
        # Everything below was queued by a machine, or does not prove otherwise.
        _queued(S1, "task", "needle", 4, commandMode="task-notification", origin={"kind": "task-notification"}),
        _queued(S1, "task-mode", "needle", 5, commandMode="task-notification"),
        _queued(S1, "task-origin", "needle", 6, origin={"kind": "task-notification"}),
        _queued(S1, "no-origin", "needle", 7, origin=None),
        _queued(S1, "no-mode", "needle", 8, commandMode=None),
        _queued(S1, "peer", "needle", 9, origin={"kind": "peer"}, isMeta=True),
        _queued(S1, "scheduled", "needle", 10, isMeta=True),
        _queued(S1, "cron", "needle", 11, origin={"kind": "cron"}),
        _queued(S1, "not-human-turn", "needle", 12, humanTurn=False),
        _queued(S1, "sidechain", "needle", 13, row={"isSidechain": True}),
        _queued(S1, "hook", "needle", 14, type="hook_additional_context", queued="queued_command"),
        _queued(S1, "other-session", "needle", 15, row={"sessionId": S2}),
        _queued(S1, "no-text", {"needle": "needle"}, 16),
        _queued(S1, "not-attachment", "needle", 17, row={"type": "system"}),
    )
    store = home.store()
    store.backfill_index()
    own = ["with-image", "older-human", "human"]
    for own_only in (True, False):
        hits = store.search_messages("needle", own_only=own_only)
        assert _ids(hits) == own and all(hit.own and hit.queued and hit.role == "user" for hit in hits)
    # The shared readers still know nothing about them.
    assert store.get_turns(S1) == () and store.search_turns(S1, "needle") == ()
    assert store.get_turns(S1, turn_id="human") == ()


def test_queued_prompts_merge_with_ordinary_hits_and_point_at_the_turn_that_follows(home: _Home) -> None:
    home.write(
        "-work-alpha", S1,
        _row(S1, "ask", "needle ask", 1),
        _row(S1, "step", [{"type": "text", "text": "working"}], 2, role="assistant"),
        _queued(S1, "correct", "needle correction: 减量处理", 3),
        _row(S1, "reply", [{"type": "text", "text": "needle reply"}], 4, role="assistant"),
        _queued(S1, "last", "needle last", 40),
    )
    home.write("-work-beta", S2, _row(S2, "beta", "needle beta", 3.5), _queued(S2, "beta-queued", "needle beta queued", 5))
    store = home.store()
    store.backfill_index()
    assert _ids(store.search_messages("needle")) == ["last", "beta-queued", "beta", "correct", "ask"]
    assert _ids(store.search_messages("needle", own_only=False)) == [
        "last", "beta-queued", "reply", "beta", "correct", "ask",
    ]
    assert _ids(store.search_messages("needle", limit=2)) == ["last", "beta-queued"]
    assert _ids(store.search_messages("needle", project="-work-beta")) == ["beta-queued", "beta"]
    assert _ids(store.search_messages("needle", since=_EPOCH + timedelta(hours=5))) == ["last", "beta-queued"]
    (hit,) = store.search_messages("减量 CORRECTION")
    assert (hit.turn_id, hit.own, hit.queued, hit.project) == ("correct", True, True, "-work-alpha")
    assert [turn.turn_id for turn in store.get_turns(S1, offset=hit.position - 1, limit=2)] == ["step", "reply"]
    last = store.search_messages("last")[0]
    assert [turn.turn_id for turn in store.get_turns(S1, offset=last.position - 1, limit=2)] == ["reply"]


def test_a_queued_prompt_that_was_sent_again_is_returned_once(home: _Home) -> None:
    minute = 1 / 60
    home.write(
        "-work-alpha", S1,
        # An interrupt handed the text back and it was sent again: one message, kept as the ordinary turn.
        _queued(S1, "queued", "needle resent", 1),
        _row(S1, "stop", "[Request interrupted by user]", 1, promptSource=None, origin=None),
        _row(S1, "resent", "needle resent\n", 1 + minute),
        # The same words at another time are another message.
        _row(S1, "before", "needle repeated", 2),
        _queued(S1, "after", "needle repeated", 2 + minute),
        _row(S1, "much-later", "needle repeated", 3),
        # What a machine wrote afterwards does not replace the user's own row.
        _queued(S1, "kept", "needle echoed", 4),
        _row(S1, "echo", "needle echoed", 4 + minute, promptSource="system"),
        _queued(S1, "elsewhere", "needle elsewhere", 5),
        # Next in the file, yet typed before the queued prompt: not a resend of it.
        _queued(S1, "typed-second", "needle shuffled", 7),
        _row(S1, "typed-first", "needle shuffled", 6),
    )
    home.write("-work-alpha", S2, _row(S2, "other", "needle elsewhere", 5 + minute))
    # A fork copies the queued row as well.
    home.write("-work-alpha", S3, _queued(S3, "elsewhere", "needle elsewhere", 5))
    store = home.store()
    store.backfill_index()
    own = ["typed-second", "typed-first", "other", "elsewhere", "kept", "much-later", "after", "before", "resent"]
    assert _ids(store.search_messages("needle")) == own
    assert [hit.turn_id for hit in store.search_messages("needle", own_only=False) if hit.own] == own


def test_an_older_index_gains_queued_prompts_without_touching_its_turns(
    home: _Home, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = home.write("-work-alpha", S1, *(_row(S1, f"u{n}", f"needle {n}", n) for n in range(30)))
    home.write("-work-alpha", S1, _queued(S1, "queued", "needle queued", 31),
               _row(S1, "quote", 'the text "queued_command" in a message', 32))
    old = home.store()
    old.backfill_index()
    old.close()
    shared = ("SELECT * FROM sessions", "SELECT rowid, * FROM turns", "SELECT * FROM seen_turns")
    with closing(sqlite3.connect(home.db)) as conn:
        # The database as the previous version left it.
        conn.executescript("DROP TABLE queued_prompts; DROP TABLE queued_scans; "
                           "DELETE FROM schema_migrations WHERE version = 4")
        before = [conn.execute(sql).fetchall() for sql in shared]

    store = home.store()
    decoded = []
    original = tail_module._decode_record
    monkeypatch.setattr(tail_module, "_decode_record", lambda line: decoded.append(line) or original(line))
    assert _ids(store.search_messages("needle", limit=1)) == ["u29"]
    assert store.backfill_index() == {"indexed": 1, "failed": 0, "bytes": path.stat().st_size, "pending": 0}
    # JSON-escaped quotes keep the message that merely mentions the token from being decoded.
    assert len(decoded) == 1
    assert _ids(store.search_messages("needle", limit=2)) == ["queued", "u29"]
    with closing(sqlite3.connect(home.db)) as conn:
        assert [conn.execute(sql).fetchall() for sql in shared] == before


def test_queued_prompts_have_their_own_cursor(home: _Home) -> None:
    path = home.write("-work-alpha", S1, _row(S1, "a", "needle a", 1), _queued(S1, "q1", "needle q1", 2))
    store = home.store()
    store.backfill_index()
    size = path.stat().st_size
    home.write("-work-alpha", S1, _queued(S1, "q2", "needle q2", 3), _row(S1, "b", "needle b", 4))
    # The workspace server catches the turns up by itself, also when it still runs an older version.
    assert store.refresh(S1) is True
    assert _ids(store.search_messages("needle")) == ["b", "q1", "a"]
    assert store.backfill_index() == {
        "indexed": 1, "failed": 0, "bytes": path.stat().st_size - size, "pending": 0,
    }
    assert _ids(store.search_messages("needle")) == ["b", "q2", "q1", "a"]


def test_queued_prompts_follow_a_replaced_truncated_or_unfinished_file(home: _Home) -> None:
    path = home.write("-work-alpha", S1, _queued(S1, "old", "needle old", 1), _queued(S1, "old2", "needle old2", 2))
    store = home.store()
    store.backfill_index()

    def stored() -> list[str]:
        with closing(sqlite3.connect(home.db)) as conn:
            return [row[0] for row in conn.execute("SELECT turn_id FROM queued_prompts ORDER BY start")]

    # Truncated and rewritten in place, longer than before.
    home.write("-work-alpha", S1, *(_queued(S1, f"new{n}", f"needle new{n}", n) for n in range(3, 7)), mode="w")
    assert store.search_messages("needle") == ()
    assert store.backfill_index()["bytes"] == 2 * path.stat().st_size
    assert stored() == ["new3", "new4", "new5", "new6"]
    # Truncated to a shorter file.
    home.write("-work-alpha", S1, _queued(S1, "short", "needle short", 7), mode="w")
    assert store.backfill_index()["pending"] == 0 and stored() == ["short"]
    # Replaced by another file under the same name.
    other = home.write("-work-beta", S1, _queued(S1, "swap", "needle swap", 8), _queued(S1, "swap2", "needle swap2", 9))
    other.replace(path)
    assert store.backfill_index()["pending"] == 0 and stored() == ["swap", "swap2"]
    # A line still being written waits for its end.
    line = json.dumps(_queued(S1, "torn", "needle torn", 10))
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line[:-9])
    assert store.backfill_index()["pending"] == 0 and stored() == ["swap", "swap2"]
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line[-9:] + "\n")
    assert store.backfill_index()["pending"] == 0 and stored() == ["swap", "swap2", "torn"]
    assert _ids(store.search_messages("needle")) == ["torn", "swap2", "swap"]
    # Moved to another project: read again under its new path.
    moved = home.projects / "-work-gamma" / path.name
    moved.parent.mkdir()
    path.rename(moved)
    assert store.search_messages("needle") == ()
    assert store.backfill_index()["bytes"] == 2 * moved.stat().st_size
    assert {hit.project for hit in store.search_messages("needle")} == {"-work-gamma"}
    moved.unlink()
    assert store.search_messages("needle") == ()


def test_a_slower_process_does_not_move_the_queued_cursor_back(home: _Home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store_module, "_REFRESH_BYTES", 4096)
    home.write("-work-alpha", S1, *(_queued(S1, f"q{n}", f"needle {n} " + "x" * 200, n) for n in range(40)))
    slow, fast = home.store(), home.store()
    assert slow.refresh(S1) is True
    original, overtaken = store_module._scan_window, []

    def scan(*args: Any, **options: Any) -> Any:
        result = original(*args, **options)
        if not overtaken:
            overtaken.append(True)
            assert fast.backfill_index()["pending"] == 0
        return result

    monkeypatch.setattr(store_module, "_scan_window", scan)
    assert slow.backfill_index(max_bytes=1)["indexed"] == 0 and overtaken
    assert slow.backfill_index() == {"indexed": 0, "failed": 0, "bytes": 0, "pending": 0}
    assert len(slow.search_messages("needle", limit=100)) == 40


def test_a_queued_prompt_longer_than_one_window_is_indexed(home: _Home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store_module, "_REFRESH_BYTES", 4096)
    path = home.write(
        "-work-alpha", S1, _queued(S1, "long", "needle " + "x" * 20_000, 1), _row(S1, "big", "y" * 20_000, 2),
        _queued(S1, "next", "needle next", 3),
    )
    store = home.store()
    assert store.backfill_index() == {"indexed": 1, "failed": 0, "bytes": 2 * path.stat().st_size, "pending": 0}
    assert _ids(store.search_messages("needle")) == ["next", "long"]
