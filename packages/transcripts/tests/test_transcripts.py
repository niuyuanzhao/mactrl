import json
import os
from pathlib import Path

import pytest

from mptranscripts import PreviewMatcher, TranscriptStore, scan_tail_jsonl
from mptranscripts.tail import live_start


def _line(turn_id, text, *, session="session", role="user", **properties):
    return json.dumps({
        "uuid": turn_id, "sessionId": session, "type": role,
        "message": {"role": role, "content": text}, **properties,
    }).encode() + b"\n"


def test_tail_bounds_physical_reads_and_starts_at_the_latest_records(tmp_path, monkeypatch):
    source = tmp_path / "large.jsonl"
    first = _line("first", "front")
    middle = _line("middle", "x" * 1_048_576)
    end = [_line(str(i), "tail") for i in range(6)]
    payload = first + middle * 3 + b"".join(end)
    source.write_bytes(payload)
    original = os.pread
    calls = []

    def observe(fd, count, offset):
        calls.append((count, offset))
        return original(fd, count, offset)

    monkeypatch.setattr(os, "pread", observe)
    result = scan_tail_jsonl(source, max_bytes=16_384, max_records=2)
    assert [row["uuid"] for row in result.records] == ["4", "5"]
    assert result.next_offset == len(payload)
    assert result.truncated and result.omitted_bytes == len(payload) - len(end[-2]) - len(end[-1])
    assert sum(count for count, _ in calls) <= 16_384
    assert all(count <= 8192 and offset >= len(payload) - 16_384 for count, offset in calls)


def test_tail_withholds_partial_lines_and_paginates_appends_without_skips(tmp_path):
    source = tmp_path / "session.jsonl"
    a, b, c = [_line(label, "Unicode π") for label in "abc"]
    source.write_bytes(a + b[:30])
    first = scan_tail_jsonl(source)
    assert [row["uuid"] for row in first.records] == ["a"]
    assert first.next_offset == len(a) and not first.truncated
    with source.open("ab") as handle:
        handle.write(b[30:] + c + b"garbage\n[]\n" + _line("d", "valid but unterminated")[:-1])
    second = scan_tail_jsonl(source, max_records=1, resume=first)
    assert [row["uuid"] for row in second.records] == ["b"]
    third = scan_tail_jsonl(source, resume=second)
    assert [row["uuid"] for row in third.records] == ["c"]
    assert third.next_offset == len(a + b + c + b"garbage\n[]\n")
    with source.open("ab") as handle:
        handle.write(b"\n")
    assert [row["uuid"] for row in scan_tail_jsonl(source, resume=third).records] == ["d"]


def test_reset_uses_prior_size_even_when_prior_cursor_precedes_the_new_end(tmp_path):
    source = tmp_path / "session.jsonl"
    first = _line("first", "old")
    source.write_bytes(first + b"x" * 1000)
    prior = scan_tail_jsonl(source)
    assert prior.next_offset == len(first)
    source.write_bytes(_line("new", "new longer turn"))
    after_truncate = scan_tail_jsonl(source, resume=prior)
    assert after_truncate.incarnation[:2] == prior.incarnation[:2]
    assert [row["uuid"] for row in after_truncate.records] == ["new"]
    replacement = tmp_path / "replacement.jsonl"
    replacement.write_bytes(_line("replacement", "y" * 120))
    replacement.replace(source)
    result = scan_tail_jsonl(source, resume=after_truncate)
    assert result.incarnation[:2] != after_truncate.incarnation[:2]
    assert [row["uuid"] for row in result.records] == ["replacement"]


def test_resume_skips_oversized_line_fragments_without_accepting_false_records(tmp_path):
    source = tmp_path / "session.jsonl"
    source.write_bytes(b"")
    prior = scan_tail_jsonl(source)
    source.write_bytes(b"x" * 300 + b'{"uuid":"false"}\n{"uuid":"real"}\n')
    records = []
    for _ in range(7):
        prior = scan_tail_jsonl(source, max_bytes=64, resume=prior)
        records.extend(prior.records)
    assert records == [{"uuid": "real"}]
    assert prior.next_offset == source.stat().st_size


def test_p1_13_actively_growing_file_over_half_max_bytes_does_not_exhaust_budget(tmp_path, monkeypatch):
    """P1-13 (S-35): Actively growing file > max_bytes/2 must not exhaust read budget on attempt 1."""
    source = tmp_path / "growing.jsonl"
    # Build initial file larger than max_bytes / 2 (e.g. max_bytes=65536, initial ~45 KiB).
    lines = [_line(f"u{i}", "payload-" + ("x" * 200)) for i in range(180)]
    source.write_bytes(b"".join(lines))
    initial_size = source.stat().st_size
    max_bytes = 65_536
    assert initial_size > max_bytes // 2

    orig_pread = os.pread
    appended = [False]

    def growing_pread(fd, count, offset):
        data = orig_pread(fd, count, offset)
        # Simulate an active writer appending bytes during the first window read so `after != before`.
        if not appended[0]:
            appended[0] = True
            with source.open("ab") as fh:
                fh.write(_line("late-append", "streamed"))
        return data

    monkeypatch.setattr(os, "pread", growing_pread)
    res = scan_tail_jsonl(source, max_bytes=max_bytes, max_records=500)
    assert appended[0] is True
    assert len(res.records) == 180
    assert res.next_offset == initial_size
    assert res.records[-1]["uuid"] == "u179"

    # Follow-up resume picks up the appended record cleanly.
    res2 = scan_tail_jsonl(source, max_bytes=max_bytes, max_records=500, resume=res)
    assert [r["uuid"] for r in res2.records] == ["late-append"]


@pytest.fixture
def store(tmp_path):
    assets = tmp_path.resolve() / "assets"
    assets.mkdir()
    value = TranscriptStore(tmp_path / "turns.db", assets)
    try:
        yield value
    finally:
        value.close()


def test_store_fts_pagination_and_replacement_invalidate_both_views(tmp_path, store):
    source = tmp_path / "session.jsonl"
    source.write_bytes(_line("a", "limits") + _line("b", "limits and sequences", role="assistant"))
    assert store.tail_session("session") is None
    store.index_session("session", source)
    with source.open("ab") as handle:
        handle.write(_line("c", "continuity") + _line("foreign", "limits", session="other"))
    store.index_session("session", source)
    store.index_session("session", source)
    assert [turn.turn_id for turn in store.get_turns("session", offset=1, limit=5)] == ["b", "c"]
    assert {turn.turn_id for turn in store.search_turns("session", "limits")} == {"a", "b"}
    assert len(store.search_turns("session", "limits", offset=1, limit=1)) == 1
    assert store.search_turns("session", '" OR *') == ()
    assert store.tail_session("session").records[-1]["uuid"] == "foreign"
    replacement = tmp_path / "next.jsonl"
    replacement.write_bytes(_line("d", "quadratic"))
    replacement.replace(source)
    assert store.get_turns("session", turn_id="a") == ()
    store.index_session("session", source)
    assert store.search_turns("session", "limits") == ()
    assert [turn.turn_id for turn in store.search_turns("session", "quadratic")] == ["d"]


@pytest.mark.parametrize("stalled", [True, False], ids=["stalled", "rounds-exhausted"])
def test_recent_assistant_texts_requires_complete_catchup(tmp_path, store, monkeypatch, stalled):
    source = tmp_path / "session.jsonl"
    source.write_bytes(_line("a", "indexed", role="assistant"))
    store.index_session("session", source)
    assert store.recent_assistant_texts("session", path=source) == ["indexed"]

    appended = b"".join(_line(label, label, role="assistant") for label in "bcd")
    if stalled:
        appended = appended[:-1]  # An incomplete final record leaves the offset short of EOF.
    else:
        monkeypatch.setattr("mptranscripts.store._REFRESH_RECORDS", 1)  # Only two pages fit the round budget.
    with source.open("ab") as handle:
        handle.write(appended)

    assert store.recent_assistant_texts("session", path=source, max_catchup_bytes=len(appended)) is None
    if stalled:
        with source.open("ab") as handle:
            handle.write(b"\n")
    assert store.recent_assistant_texts("session", path=source) == ["indexed", "b", "c", "d"]


def test_index_builds_from_start_in_bounded_pages_without_losing_old_turns(tmp_path, store):
    source = tmp_path / "session.jsonl"
    records = [_line(str(i), "searchable") for i in range(10)]
    source.write_bytes(b"".join(records))
    assert store.tail_session("session") is None
    first = store.index_session("session", source, max_bytes=300, max_records=1)
    assert first.next_offset == len(records[0])
    assert [row["uuid"] for row in first.records] == ["0"]
    for _ in range(10):
        latest = store.index_session("session", source, max_bytes=300)
    assert latest.next_offset == source.stat().st_size
    assert [turn.turn_id for turn in store.get_turns("session")] == [str(i) for i in range(10)]


def test_exact_turn_attestation_checks_role_provenance_and_source_bytes(tmp_path, store):
    source = tmp_path / "session.jsonl"
    source.write_bytes(
        _line("a", "original") + _line("b", "automatic", isMeta=True) +
        _line("c", [{"type": "tool_result"}, {"type": "text", "text": "not human"}])
    )
    store.index_session("session", source)
    assert store.get_turns("session", turn_id="a")[0].verified is True
    assert store.get_turns("session", turn_id="b")[0].verified is False
    assert store.get_turns("session", turn_id="c")[0].verified is False
    with source.open("r+b") as handle:
        handle.write(_line("a", "modified"))
    assert store.get_turns("session", turn_id="a")[0].verified is False


def test_assets_reject_escape_and_preview_index_uses_metadata_only(tmp_path, store, monkeypatch):
    assets = tmp_path / "assets"
    (assets / "a.pdf").write_bytes(b"asset")
    (tmp_path / "external.pdf").write_bytes(b"external")
    (assets / "linked.pdf").symlink_to(tmp_path / "external.pdf")
    assert store.read_asset("a.pdf") == b"asset"
    for unsafe in ["../external.pdf", "linked.pdf", str(assets / "a.pdf")]:
        with pytest.raises(ValueError):
            store.read_asset(unsafe)

    def reject_open(*args, **kwargs):
        pytest.fail("Preview matching must not open file bodies")

    monkeypatch.setattr(Path, "open", reject_open)
    matcher = PreviewMatcher()
    matcher.update_session("s2", [assets / "linked.pdf"])
    matcher.update_session("s1", [assets / ".." / "external.pdf"])
    assert matcher.match(tmp_path / "external.pdf") == ("s1", "s2")
    matcher.update_session("s2", [assets / "a.pdf"])
    matcher.update_session("s1", [])
    assert matcher.match(tmp_path / "external.pdf") == ()
    assert matcher.match(assets / "a.pdf") == ("s2",)


def test_asset_root_and_ancestors_must_be_real(tmp_path):
    root = tmp_path.resolve()
    actual = root / "actual"
    actual.mkdir()
    (actual / "assets").mkdir()
    alias = root / "alias"
    alias.symlink_to(actual, target_is_directory=True)
    for unsafe in (alias, alias / "assets"):
        with pytest.raises(OSError):
            TranscriptStore(root / "turns.db", unsafe)


def test_asset_reads_stay_under_pinned_root_and_reject_nonregular_leaves(tmp_path, store, monkeypatch):
    assets = tmp_path / "assets"
    (assets / "one").mkdir()
    (assets / "one" / "a.txt").write_bytes(b"pinned")
    moved = assets.rename(tmp_path / "moved")
    assets.mkdir()
    (assets / "one").mkdir()
    (assets / "one" / "a.txt").write_bytes(b"replacement")
    (moved / "linked").symlink_to(assets / "one", target_is_directory=True)
    os.mkfifo(moved / "pipe")
    original = os.open

    def check_open(path, flags, *args, **kwargs):
        if str(path) == "pipe":
            assert flags & os.O_NONBLOCK and flags & os.O_NOFOLLOW
            assert kwargs.get("dir_fd") is not None
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", check_open)
    assert store.read_asset("one/a.txt") == b"pinned"
    for unsafe in ("linked/a.txt", "one", "pipe"):
        with pytest.raises(ValueError):
            store.read_asset(unsafe)
    pinned_fd = store._asset_fd
    store.close()
    with pytest.raises(OSError):
        os.fstat(pinned_fd)
    with pytest.raises(ValueError, match="closed"):
        store.read_asset("one/a.txt")


def test_scan_and_index_reject_symlinks_and_nonregular_sources(tmp_path, store, monkeypatch):
    source = tmp_path / "session.jsonl"
    source.write_bytes(_line("a", "original"))
    alias = tmp_path / "alias.jsonl"
    alias.symlink_to(source)
    fifo = tmp_path / "fifo.jsonl"
    os.mkfifo(fifo)
    original = os.open

    def check_open(path, flags, *args, **kwargs):
        if Path(path) in (alias, fifo):
            assert flags & os.O_NONBLOCK and flags & os.O_NOFOLLOW
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", check_open)
    for operation in (scan_tail_jsonl, lambda path: store.index_session("session", path)):
        with pytest.raises(OSError):
            operation(alias)
        with pytest.raises(ValueError):
            operation(fifo)


def test_truncated_read_retry_cannot_spend_a_second_byte_budget(tmp_path, monkeypatch):
    source = tmp_path / "session.jsonl"
    source.write_bytes(b"x" * 300)
    original = os.pread
    requested = 0

    def truncate_mid_read(fd, count, offset):
        nonlocal requested
        requested += count
        if requested == count:
            source.write_bytes(_line("new", "replacement"))
        return original(fd, count, offset)

    monkeypatch.setattr(os, "pread", truncate_mid_read)
    with pytest.raises(OSError, match="budget"):
        scan_tail_jsonl(source, max_bytes=150)
    assert requested <= 150


def test_retry_can_recover_when_a_consistent_window_still_fits(tmp_path, monkeypatch):
    source = tmp_path / "session.jsonl"
    source.write_bytes(_line("old", "first"))
    replacement = _line("new", "replacement")
    original = os.pread
    requested = []

    def replace_mid_read(fd, count, offset):
        requested.append(count)
        if len(requested) == 1:
            source.write_bytes(replacement)
        return original(fd, count, offset)

    monkeypatch.setattr(os, "pread", replace_mid_read)
    result = scan_tail_jsonl(source, max_bytes=300)
    assert [record["uuid"] for record in result.records] == ["new"]
    assert len(requested) == 2 and sum(requested) <= 300


@pytest.mark.parametrize("new_text", ["new data", "replacement has more bytes"])
def test_truncate_regrow_on_the_same_inode_resets_tail_and_persisted_index(tmp_path, store, new_text):
    source = tmp_path / "session.jsonl"
    source.write_bytes(_line("old", "obsolete"))
    tail = store.index_session("session", source)
    assert tail.boundary_digest and tail.boundary_length
    assert store.get_turns("session", turn_id="old")[0].verified
    source.write_bytes(_line("new", new_text))
    after = scan_tail_jsonl(source, resume=tail)
    assert after.reset and after.incarnation[:2] == tail.incarnation[:2]
    assert [record["uuid"] for record in after.records] == ["new"]
    reopened = TranscriptStore(tmp_path / "turns.db", tmp_path.resolve() / "assets")
    try:
        assert reopened.index_session("session", source).reset
        assert reopened.get_turns("session", turn_id="old") == ()
        assert reopened.search_turns("session", "obsolete") == ()
        assert reopened.get_turns("session", turn_id="new")[0].verified
    finally:
        reopened.close()


@pytest.mark.parametrize("flag", ["isCompactSummary", "isVisibleInTranscriptOnly", "isMeta"])
def test_transcript_only_records_never_attest_as_human(tmp_path, store, flag):
    source = tmp_path / "session.jsonl"
    source.write_bytes(_line("a", "visible output", **{flag: "truthy"}))
    store.index_session("session", source)
    assert not store.get_turns("session", turn_id="a")[0].verified


@pytest.mark.parametrize("duplicate", [
    _line("a", "original"), _line("a", "other", role="assistant"), b'{"uuid":"a","type":"system"}\n',
])
def test_duplicate_ids_are_never_exact_witnesses_even_across_pages(tmp_path, store, duplicate):
    source = tmp_path / "session.jsonl"
    first = _line("a", "original")
    source.write_bytes(first + duplicate)
    store.index_session("session", source, max_records=1)
    assert not store.get_turns("session", turn_id="a")[0].verified
    store.index_session("session", source)
    assert store.get_turns("session", turn_id="a") == ()
    assert not store.get_turns("session")[0].verified
    source.write_bytes(first)
    assert store.index_session("session", source).reset
    assert store.get_turns("session", turn_id="a")[0].verified
    with source.open("ab") as handle:
        handle.write(duplicate)
    assert not store.get_turns("session", turn_id="a")[0].verified
    store.index_session("session", source)
    assert store.get_turns("session", turn_id="a") == ()


def test_exact_witness_checks_preceding_lf_and_same_fd_snapshot(tmp_path, store, monkeypatch):
    source = tmp_path / "session.jsonl"
    first = _line("a", "first")
    source.write_bytes(first + _line("b", "second"))
    store.index_session("session", source)
    assert store.get_turns("session", turn_id="b")[0].verified
    original = os.pread
    boundary_fds = []

    def missing_lf(fd, count, offset):
        if count == 1 and offset == len(first) - 1:
            boundary_fds.append(fd)
            return b" "
        return original(fd, count, offset)

    monkeypatch.setattr(os, "pread", missing_lf)
    assert not store.get_turns("session", turn_id="b")[0].verified
    assert len(boundary_fds) == 1

    def append_while_attesting(fd, count, offset):
        raw = original(fd, count, offset)
        if offset == len(first):
            with source.open("ab") as handle:
                handle.write(_line("b", "duplicate"))
        return raw

    monkeypatch.setattr(os, "pread", append_while_attesting)
    assert not store.get_turns("session", turn_id="b")[0].verified


def test_exact_witness_uses_one_sql_snapshot_across_a_competing_reindex(tmp_path, store):
    old = tmp_path / "old.jsonl"
    new = tmp_path / "new.jsonl"
    old.write_bytes(_line("a", "old content"))
    new.write_bytes(_line("a", "replacement"))
    store.index_session("session", old)
    writer = TranscriptStore(tmp_path / "turns.db", tmp_path.resolve() / "assets")
    seen = []

    def reindex_on_query(statement):
        if statement.startswith("SELECT turns."):
            seen.append(writer.index_session("session", new).reset)

    try:
        store._store.read(lambda conn: conn.set_trace_callback(reindex_on_query))
        turns = store.get_turns("session", turn_id="a")
        assert seen == [True]
        assert [(turn.text, turn.verified) for turn in turns] == [("replacement", True)]
    finally:
        store._store.read(lambda conn: conn.set_trace_callback(None))
        writer.close()


@pytest.mark.parametrize("query", ["word\x00", "\ud800"])
def test_search_rejects_unbindable_fts_queries(tmp_path, store, query):
    source = tmp_path / "session.jsonl"
    source.write_bytes(_line("a", "word"))
    store.index_session("session", source)
    assert store.search_turns("session", query) == ()
    assert [turn.turn_id for turn in store.search_turns("session", "word")] == ["a"]


def test_preview_matches_file_identity_but_does_not_case_fold_paths(tmp_path, monkeypatch):
    requested = tmp_path / "Preview.pdf"
    requested.write_bytes(b"preview")
    variant = tmp_path / "preview.pdf"
    distinct = tmp_path / "distinct.pdf"
    distinct.write_bytes(b"different")
    original = Path.stat

    def stat_path(path, **kwargs):
        if path == variant:
            return original(requested, **kwargs)
        return original(path, **kwargs)

    matcher = PreviewMatcher()
    matcher.update_session("session", [requested])
    with monkeypatch.context() as context:
        context.setattr(Path, "stat", stat_path)
        assert matcher.match(variant) == ("session",)
        assert matcher.match(distinct) == ()

    def stat_case_sensitive(path, **kwargs):
        return original(distinct if path == variant else path, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(Path, "stat", stat_case_sensitive)
        matcher.update_session("other", [variant])
        assert matcher.match(variant) == ("other",)
        assert matcher.match(requested) == ("session",)
    absent = tmp_path / "Future.pdf"
    matcher.update_session("future", [absent])
    assert matcher.match(tmp_path / "future.pdf") == ()
    assert matcher.match(absent) == ("future",)


def test_upgrade_discards_unproven_legacy_index_but_keeps_source_registration(tmp_path):
    from mpcore.sqlite import Migration, SqliteStore

    from mptranscripts.store import _SCHEMA

    source = tmp_path / "session.jsonl"
    source.write_bytes(_line("a", "current"))
    info = source.stat()
    db = tmp_path / "turns.db"
    legacy = SqliteStore(db, (Migration(1, "transcripts", _SCHEMA),))

    def seed(conn):
        conn.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)", (
            "session", str(source), info.st_dev, info.st_ino, info.st_size, info.st_size,
        ))
        conn.execute("INSERT INTO turns VALUES (1, 'session', 'a', 'user', 'legacy', 0, ?)", (info.st_size,))

    try:
        legacy.transaction(seed)
    finally:
        legacy.close()
    store = TranscriptStore(db, tmp_path.resolve())
    try:
        assert store.get_turns("session", turn_id="a") == ()
        assert store.tail_session("session").records[0]["uuid"] == "a"
        assert store.index_session("session", source).reset
        assert store.get_turns("session", turn_id="a")[0].verified
        assert store.search_turns("session", "legacy") == ()
    finally:
        store.close()


def test_s10_oversized_jsonl_line_does_not_latch_lossless_false(tmp_path, store):
    """S-10: a single line larger than _REFRESH_BYTES (or max_bytes) keeps lossless=1 and attests later human turns."""
    source = tmp_path / "oversized.jsonl"
    big_tool_result = json.dumps({
        "uuid": "big-1", "sessionId": "session", "type": "user",
        "toolUseResult": {"status": "ok"},
        "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tu-1", "content": "A" * 20_000},
        ]},
    }).encode() + b"\n"
    human_turn = _line("human-2", "Explain spectral radius.", session="session")
    source.write_bytes(big_tool_result + human_turn)

    # Index with a tight max_bytes smaller than big_tool_result (simulating >8 MiB line vs 8 MiB _REFRESH_BYTES).
    for _ in range(4):
        res = store.index_session("session", source, max_bytes=4096, max_records=100)
        if res.next_offset >= res.incarnation[2]:
            break
    turns = store.get_turns("session", turn_id="human-2")
    assert len(turns) == 1 and turns[0].verified is True

    # Negative control: if a later turn reuses the oversized line's UUID, ambiguity is still detected!
    with source.open("ab") as handle:
        handle.write(_line("big-1", "spoofed duplicate uuid", session="session"))
    store.index_session("session", source, max_bytes=4096, max_records=100)
    assert store.get_turns("session", turn_id="big-1") == ()


def test_p1_13_active_append_budget_covers_grown_next_iteration_and_resume_boundary(tmp_path, monkeypatch):
    """P1-13 (S-35): active appends exceeding remaining budget on the NEXT read (including resume witness) never raise OSError."""
    # Case 1: 31,820B initial + 2,400B appended mid-read under max_bytes=65536
    # remaining = 65536 - 31820 = 33716, next_needed = 34220 > 33716.
    source = tmp_path / "active_initial.jsonl"
    rec = _line("a", "x" * 200)
    count = 31820 // len(rec)
    initial_body = rec * count
    pad_len = 31820 - len(initial_body)
    if pad_len > 0:
        initial_body = initial_body[:-len(rec)] + _line("a", "x" * (200 + pad_len))
    assert len(initial_body) == 31820
    source.write_bytes(initial_body)

    append_chunk = _line("appended", "y" * (2400 - len(_line("appended", ""))))
    assert len(append_chunk) == 2400

    orig_pread = os.pread
    appended_once = False

    def append_on_first_pread(fd, n, offset):
        nonlocal appended_once
        data = orig_pread(fd, n, offset)
        if not appended_once:
            appended_once = True
            with source.open("ab") as handle:
                handle.write(append_chunk)
        return data

    monkeypatch.setattr(os, "pread", append_on_first_pread)
    res1 = scan_tail_jsonl(source, max_bytes=65536)
    assert res1.next_offset == 31820
    assert len(res1.records) > 0

    # Case 2: resume tail with 256B boundary, delta=32,584B + 60B mid-read under max_bytes=65536
    # remaining = 65536 - 256 - 32584 = 32696, next_needed = 256 + 32644 = 32900 > 32696.
    monkeypatch.setattr(os, "pread", orig_pread)
    source2 = tmp_path / "active_resume.jsonl"
    prefix = _line("p0", "z" * 400)
    source2.write_bytes(prefix)
    prev = scan_tail_jsonl(source2, max_bytes=65536)
    assert prev.boundary_length == 256

    d_rec = _line("d", "w" * 200)
    d_count = 32584 // len(d_rec)
    delta_body = d_rec * d_count
    d_pad = 32584 - len(delta_body)
    if d_pad > 0:
        delta_body = delta_body[:-len(d_rec)] + _line("d", "w" * (200 + d_pad))
    assert len(delta_body) == 32584
    with source2.open("ab") as handle:
        handle.write(delta_body)

    small_tail = b'{"uuid":"t","type":"user","text":"' + b"q" * 23 + b'"}\n'
    assert len(small_tail) == 60

    appended_resume = False

    def append_on_resume_data(fd, n, offset):
        nonlocal appended_resume
        data = orig_pread(fd, n, offset)
        if not appended_resume and offset >= prev.next_offset:
            appended_resume = True
            with source2.open("ab") as handle:
                handle.write(small_tail)
        return data

    monkeypatch.setattr(os, "pread", append_on_resume_data)
    res2 = scan_tail_jsonl(source2, max_bytes=65536, resume=prev)
    assert not res2.reset
    assert res2.next_offset == prev.next_offset + 32584


def _compact(record):
    return json.dumps(record, separators=(",", ":")).encode() + b"\n"


def _boundary(*kept, uuid="b", **properties):
    return _compact({"type": "system", "subtype": "compact_boundary", "uuid": uuid, **properties, "compactMetadata": {
        "preservedSegment": {"headUuid": kept[0], "anchorUuid": uuid, "tailUuid": kept[-1]}, "preservedMessages": {"anchorUuid": uuid, "uuids": [*kept]}} if kept else {}})


def test_the_live_part_begins_with_what_the_last_compaction_kept(tmp_path):
    source = tmp_path / "session.jsonl"

    def start(*lines):
        source.write_bytes(b"".join(lines))
        with source.open("rb") as handle:
            handle.seek(3)
            found = live_start(handle)
            assert handle.tell() == 3
        return found

    a, b, c = (_compact({"type": "user", "parentUuid": "b1", "uuid": name}) for name in ("a1", "b1", "c1"))
    quoted = _compact({"type": "user", "uuid": "q", "message": {"content": '{"subtype":"compact_boundary","uuid":"a1"}'}, "nested": {"subtype": "compact_boundary"}})
    assert start() == 0 and start(a, b, quoted) == 0
    assert start(a, b, c, _boundary("b1", "c1"), quoted) == len(a)
    assert start(a, _boundary("a1", uuid="old"), b, c, _boundary("c1"), a) == len(a + _boundary("a1", uuid="old") + b)
    assert start(a, b, _boundary(), c) == len(a + b)
    assert start(a, b, _boundary("gone", "b1"), c) == len(a)
    assert start(a, b, _boundary("b1"), c, _boundary("c1", isSidechain=True)) == len(a)
    assert start(a, b, _boundary("b1"), c, _boundary("c1")[:-1]) == len(a)
