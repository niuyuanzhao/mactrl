import os
import stat
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Semaphore

import pytest

from mpcore.fs import DigestMismatchError, sha256_hex
from mpknowledge import GraphitiAdapter, KnowledgeVault, graphiti, vault as vault_module


@pytest.fixture
def vault(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    value = KnowledgeVault(root, tmp_path / "notes.db")
    try:
        yield value, root
    finally:
        value.close()


def test_vault_incremental_sync_detects_replacements_and_removes_deleted_notes(vault, monkeypatch):
    store, root = vault
    old = root / "a.md"
    stable = root / "b.md"
    old.write_text("old keyword", encoding="utf-8")
    stable.write_text("stable keyword", encoding="utf-8")
    assert store.sync_from_vault().indexed == 2
    original = vault_module._open_regular
    opened = []

    def record_open(path, *, dir_fd):
        opened.append(path)
        return original(path, dir_fd=dir_fd)

    monkeypatch.setattr(vault_module, "_open_regular", record_open)
    unchanged = store.sync_from_vault()
    assert (unchanged.indexed, unchanged.removed) == (0, 0)
    assert opened == []
    new = root / "replacement"
    new.write_text("new keyword", encoding="utf-8")
    new.replace(old)
    stable.unlink()
    changed = store.sync_from_vault()
    assert (changed.indexed, changed.removed) == (1, 1)
    assert opened == ["a.md"]
    assert store.get_note("a.md").content == "new keyword"
    assert store.get_note("b.md") is None
    assert not store.query_notes("stable") and not store.query_notes("old")


def test_exclusions_apply_before_limit_without_implicit_sync_or_profile_reads(vault, monkeypatch):
    store, root = vault
    (root / "a.md").write_text("limit limit limit", encoding="utf-8")
    (root / "b.md").write_text("limit with sequence information", encoding="utf-8")
    (root / "profile.md").write_text("limit private context", encoding="utf-8")
    store.sync_from_vault()
    (root / "pending.md").write_text("pending limit", encoding="utf-8")
    assert store.get_profile() == "limit private context"
    assert store.get_note("profile.md") is None
    with pytest.raises(ValueError):
        store.read_vault_asset("PROFILE.md")
    assert store.query_notes("limit", limit=1)[0].note.id == "a.md"

    def reject_walk(*args, **kwargs):
        pytest.fail("A read must not scan the vault")

    monkeypatch.setattr(vault_module, "_markdown_files", reject_walk)
    assert [hit.note.id for hit in store.query_notes("limit", exclude_ids=iter(("a.md",)), limit=1)] == ["b.md"]
    assert store.query_notes("limit", exclude_ids=("a.md", "b.md")) == ()
    assert store.query_notes("pending") == ()
    assert store.query_notes('" OR *') == ()
    assert store.get_note("pending.md") is None


@pytest.mark.parametrize(("exclude_ids", "error"), [
    ("a.md", TypeError), (b"a.md", TypeError), (bytearray(b"a.md"), TypeError), (7, TypeError),
    (None, TypeError), ((1,), TypeError), (("a.md", False), TypeError), ((None,), TypeError),
    (("",), ValueError), (("a.md\0",), ValueError), (("a.md\ud800",), ValueError),
])
def test_vault_rejects_malformed_exclusions_before_retrieval(vault, exclude_ids, error, monkeypatch):
    store, _ = vault

    def reject_read(*args, **kwargs):
        pytest.fail("Malformed exclusions must not reach SQLite")

    monkeypatch.setattr(store._store, "read", reject_read)
    with pytest.raises(error, match="exclude_ids|Excluded note IDs"):
        store.query_notes("limit", exclude_ids=exclude_ids)


def test_approved_note_write_is_separate_from_index_and_rejects_unsafe_paths(vault, tmp_path):
    store, root = vault
    outside = tmp_path / "external.md"
    outside.write_text("unchanged", encoding="utf-8")
    (root / "escape.md").symlink_to(outside)
    for approval in (False, 1, "yes", None):
        with pytest.raises(PermissionError):
            store.write_note("denied.md", "denied", approved_write=approval, if_absent=True)
    assert not (root / "denied.md").exists()
    for target in ("../external.md", "escape.md", "nested/../in-root.md", "profile.md", "PROFILE.MD", "bad.txt"):
        with pytest.raises(ValueError):
            store.write_note(target, "changed", approved_write=True, if_absent=True)
    assert outside.read_text(encoding="utf-8") == "unchanged"
    receipt = store.write_note("math/guide.md", "# Limits", approved_write=True, if_absent=True)
    assert receipt.mode == "create_exclusive" and receipt.bytes_written == 8
    assert (root / "math/guide.md").read_text(encoding="utf-8") == "# Limits"
    assert store.get_note("math/guide.md") is None
    store.sync_from_vault()
    assert store.get_note("math/guide.md").content == "# Limits"


def test_vault_assets_reject_escape_and_sync_never_indexes_symlinked_notes(vault, tmp_path):
    store, root = vault
    outside = tmp_path / "external.png"
    outside.write_bytes(b"outside")
    assets = root / "Assets"
    assets.mkdir()
    (assets / "figure.png").write_bytes(b"asset")
    (root / "escape.md").symlink_to(outside)
    (assets / "escape.png").symlink_to(outside)
    (root / "linked").symlink_to(tmp_path, target_is_directory=True)
    assert store.read_vault_asset("figure.png") == b"asset"
    for unsafe in ("escape.png", "escape.md", "../external.png", "linked/external.png", "Assets/figure.png", "note.md", "asset.bin"):
        with pytest.raises(ValueError):
            store.read_vault_asset(unsafe)
    assert store.sync_from_vault().indexed == 0
    assert store.query_notes("outside") == ()


def test_failed_sync_does_not_publish_partial_index(vault):
    store, root = vault
    (root / "ok.md").write_text("existing", encoding="utf-8")
    store.sync_from_vault()
    (root / "ok.md").write_text("updated", encoding="utf-8")
    (root / "invalid.md").write_bytes(b"\xff")
    with pytest.raises(UnicodeDecodeError):
        store.sync_from_vault()
    assert store.get_note("ok.md").content == "existing"


def test_vault_pins_root_and_refuses_symlink_ancestors(vault, tmp_path):
    store, root = vault
    (root / "profile.md").write_text("original profile", encoding="utf-8")
    (root / "Assets").mkdir()
    (root / "Assets" / "asset.png").write_bytes(b"original asset")
    (root / "main.md").write_text("original note", encoding="utf-8")
    original = root.rename(tmp_path / "moved")
    root.mkdir()
    (root / "profile.md").write_text("replacement profile", encoding="utf-8")
    (root / "Assets").mkdir()
    (root / "Assets" / "asset.png").write_bytes(b"replacement asset")
    (root / "main.md").write_text("replacement note", encoding="utf-8")

    assert store.get_profile() == "original profile"
    assert store.read_vault_asset("asset.png") == b"original asset"
    assert store.sync_from_vault().indexed == 1
    assert store.get_note("main.md").content == "original note"
    store.write_note("created.md", "original root only", approved_write=True, if_absent=True)
    assert (original / "created.md").is_file() and not (root / "created.md").exists()
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    db = tmp_path / "unopened.db"
    with pytest.raises((ValueError, OSError)):
        KnowledgeVault(alias / "vault", db)
    assert not db.exists()
    store.close()
    with pytest.raises((ValueError, OSError)):
        store.read_vault_asset("asset.png")


def test_note_publication_keeps_the_open_parent_during_rename(vault, tmp_path, monkeypatch):
    store, root = vault
    parent = root / "nested"
    parent.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    original = root / "original"
    original_lock = vault_module._note_lock

    def move_parent_after_admission(parent_fd, name):
        parent.rename(original)
        parent.symlink_to(outside, target_is_directory=True)
        return original_lock(parent_fd, name)

    monkeypatch.setattr(vault_module, "_note_lock", move_parent_after_admission)
    receipt = store.write_note("nested/note.md", "pinned", approved_write=True, if_absent=True)
    assert (original / "note.md").read_text(encoding="utf-8") == "pinned"
    assert receipt.ino == (original / "note.md").stat().st_ino
    assert list(outside.iterdir()) == []


def test_profile_name_and_both_indexed_and_current_aliases_are_excluded(vault):
    store, root = vault
    for name in ("a-stale.md", "b-current.md", "z-note.md"):
        (root / name).write_text("marker", encoding="utf-8")
    store.sync_from_vault()
    profile = root / "profile.md"
    os.link(root / "a-stale.md", profile)
    (root / "a-stale.md").unlink()
    (root / "a-stale.md").write_text("replacement", encoding="utf-8")
    (root / "b-current.md").unlink()
    os.link(profile, root / "b-current.md")
    (root / "Assets").mkdir()
    os.link(profile, root / "Assets" / "figure.png")
    assert store.get_note("a-stale.md") is None
    assert store.get_note("b-current.md") is None
    assert [match.note.id for match in store.query_notes("marker", limit=1)] == ["z-note.md"]
    assert store.get_profile() == "marker"
    for path in ("./PROFILE.MD", "figure.png", "b-current.md"):
        with pytest.raises(ValueError):
            store.read_vault_asset(path)
    with pytest.raises(ValueError):
        store.write_note("b-current.md", "new", approved_write=True, expected_digest=sha256_hex(b"marker"))
    result = store.sync_from_vault()
    assert (result.indexed, result.removed) == (1, 1)
    assert store.get_note("a-stale.md").content == "replacement"
    assert store.get_note("b-current.md") is None


def test_nonregular_inputs_are_not_read_even_when_replaced_at_open(vault, monkeypatch):
    store, root = vault
    (root / "note.md").write_text("old", encoding="utf-8")
    store.sync_from_vault()
    (root / "note.md").write_text("changed", encoding="utf-8")
    (root / "Assets").mkdir()
    for name in ("profile.md", "existing.md", ".locked.md.lock"):
        os.mkfifo(root / name)
    os.mkfifo(root / "Assets" / "asset.png")
    original = os.open
    raced = False

    def fifo_at_open(path, flags, *args, dir_fd=None):
        nonlocal raced
        if path == "note.md" and not raced:
            raced = True
            (root / path).unlink()
            os.mkfifo(root / path)
        if path in ("note.md", "profile.md", "asset.png", "existing.md", ".locked.md.lock"):
            assert dir_fd is not None
            assert flags & os.O_NONBLOCK and flags & os.O_NOFOLLOW
        return original(path, flags, *args, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", fifo_at_open)
    for attempt in (
        store.get_profile,
        lambda: store.read_vault_asset("asset.png"),
        lambda: store.write_note("existing.md", "bad", approved_write=True, expected_digest=sha256_hex(b"")),
        lambda: store.write_note("locked.md", "bad", approved_write=True, if_absent=True),
        store.sync_from_vault,
    ):
        with pytest.raises(ValueError):
            attempt()
    assert raced and store.get_note("note.md").content == "old"
    assert not (root / "locked.md").exists()


@pytest.mark.parametrize("query", ["marker\x00", "marker\ud800", "\udfff", "  "])
def test_invalid_fts_text_is_a_no_match(vault, query):
    store, root = vault
    (root / "note.md").write_text("marker", encoding="utf-8")
    store.sync_from_vault()
    assert store.query_notes(query) == ()
    assert len(store.query_notes("marker")) == 1


def test_note_write_requires_exactly_one_precondition_and_rejects_conflicts(vault):
    store, root = vault
    target = root / "note.md"
    target.write_bytes(b"base")
    base = sha256_hex(b"base")
    for options in ({}, {"if_absent": 1}, {"expected_digest": "abc"},
                    {"expected_digest": base, "if_absent": True}):
        with pytest.raises(ValueError):
            store.write_note("note.md", "not written", approved_write=True, **options)
    with pytest.raises(DigestMismatchError):
        store.write_note("note.md", "not written", approved_write=True, if_absent=True)
    with pytest.raises(DigestMismatchError) as caught:
        store.write_note("note.md", "not written", approved_write=True, expected_digest="0" * 64)
    assert caught.value.actual_digest == base and target.read_bytes() == b"base"
    with pytest.raises(DigestMismatchError):
        store.write_note("missing/note.md", "not written", approved_write=True, expected_digest=base)
    assert not (root / "missing").exists()
    receipt = store.write_note("note.md", "committed", approved_write=True, expected_digest=base)
    assert receipt.mode == "atomic" and receipt.digest == sha256_hex(b"committed")
    assert target.read_bytes() == b"committed" and stat.S_IMODE(target.stat().st_mode) == 0o600


@pytest.mark.parametrize("create", [True, False])
def test_two_writers_with_the_same_precondition_commit_once(vault, create):
    store, root = vault
    if not create:
        (root / "note.md").write_bytes(b"base")
    options = {"if_absent": True} if create else {"expected_digest": sha256_hex(b"base")}
    ready = Barrier(2, timeout=5)

    def write(text):
        ready.wait()
        try:
            store.write_note("note.md", text, approved_write=True, **options)
        except DigestMismatchError:
            return None
        return text

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(write, ("first", "second")))
    assert outcomes.count(None) == 1
    assert (root / "note.md").read_text(encoding="utf-8") == next(item for item in outcomes if item)
    assert not list(root.glob(".note-*.tmp"))


def test_create_precondition_cannot_replace_a_concurrent_publication(vault, monkeypatch):
    store, root = vault
    original = os.link

    def publish_concurrently(src, dst, *, src_dir_fd, dst_dir_fd, follow_symlinks):
        assert src_dir_fd == dst_dir_fd and follow_symlinks is False
        (root / dst).write_bytes(b"first publisher")
        return original(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os, "link", publish_concurrently)
    with pytest.raises(DigestMismatchError):
        store.write_note("note.md", "second publisher", approved_write=True, if_absent=True)
    assert (root / "note.md").read_bytes() == b"first publisher"
    assert not list(root.glob(".note-*.tmp"))


def test_digest_update_aborts_if_the_checked_entry_changes_before_publication(vault, monkeypatch):
    store, root = vault
    note = root / "note.md"
    note.write_bytes(b"base")
    original_fsync = os.fsync

    def replace_during_stage_fsync(fd):
        if stat.S_ISREG(os.fstat(fd).st_mode):
            replacement = root / "new"
            replacement.write_bytes(b"new version")
            replacement.replace(note)
        original_fsync(fd)

    monkeypatch.setattr(os, "fsync", replace_during_stage_fsync)
    with pytest.raises(DigestMismatchError):
        store.write_note("note.md", "outdated", approved_write=True, expected_digest=sha256_hex(b"base"))
    assert note.read_bytes() == b"new version"
    assert not list(root.glob(".note-*.tmp"))


def test_graphiti_uses_one_descriptor_flow_for_facts_and_nodes():
    calls = []

    def transport(endpoint, tool, args, *, timeout_s):
        assert 0 < timeout_s <= 5
        calls.append((endpoint, tool, args))
        key = "facts" if tool == "search_memory_facts" else "nodes"
        return {key: [{"name": "one"}, {"name": "two"}]}

    endpoint = "https://graph.example/mcp"
    graph = GraphitiAdapter(endpoint, transport=transport, resolver=lambda host: ("1.1.1.1",))
    for kind in ("facts", "nodes"):
        result = graph.query(kind, "limits", limit=1)
        assert result.degraded is False and result.error is None
        assert result.items == ({"name": "one"},)
    assert calls == [
        (endpoint, "search_memory_facts", {"query": "limits", "max_facts": 1}),
        (endpoint, "search_nodes", {"query": "limits", "max_nodes": 1}),
    ]


def test_graphiti_validates_egress_on_each_call_before_dispatch():
    addresses = iter((("1.1.1.1",), ("127.0.0.1",)))
    calls = []

    def transport(*args, timeout_s):
        calls.append(args)
        return {"facts": []}

    graph = GraphitiAdapter("https://graph.example/mcp", transport=transport, resolver=lambda host: next(addresses))
    assert graph.query("facts", "limits").degraded is False
    denied = graph.query("facts", "limits")
    assert denied.degraded is True and denied.error == "egress_denied"
    assert len(calls) == 1


@pytest.mark.parametrize(("response", "code"), [
    ({"facts": []}, None),
    ({"facts": [], "isError": True}, "remote_error"),
    ({"facts": [], "success": False}, "remote_error"),
    ({"nodes": []}, "invalid_response"),
    ({"facts": [False]}, "invalid_response"),
    (TimeoutError("sensitive diagnostics"), "transport_error"),
])
def test_graphiti_distinguishes_empty_success_from_failure(response, code):
    def transport(*args, timeout_s):
        if isinstance(response, Exception):
            raise response
        return response

    graph = GraphitiAdapter("https://graph.example", transport=transport, resolver=lambda host: ("1.1.1.1",))
    result = graph.query("facts", "limit")
    assert result.items == () and result.error == code and result.degraded is (code is not None)


@pytest.mark.parametrize("blocked_stage", ["dns", "transport"])
def test_graphiti_deadline_bounds_caller_and_holds_worker_slot_until_completion(monkeypatch, blocked_stage):
    started, release, finished = Event(), Event(), Event()
    slots = Semaphore(1)
    monkeypatch.setattr(graphiti, "_REQUEST_SLOTS", slots)
    calls = []

    def block():
        started.set()
        assert release.wait(5)
        finished.set()

    def resolver(host):
        calls.append("dns")
        if blocked_stage == "dns":
            block()
        return ("1.1.1.1",)

    def transport(*args, timeout_s):
        calls.append("transport")
        if blocked_stage == "transport":
            block()
        return {"facts": []}

    graph = GraphitiAdapter("https://graph.example", transport=transport, resolver=resolver, timeout_s=0.05)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            query = pool.submit(graph.query, "facts", "limit")
            assert started.wait(1)
            result = query.result(timeout=1)
            assert result.degraded and result.error == "deadline_exceeded"
            for _ in range(5):
                assert graph.query("facts", "limit").error == "deadline_exceeded"
            assert not finished.is_set()
        finally:
            release.set()
    assert slots.acquire(timeout=2) and finished.is_set()
    assert calls == (["dns"] if blocked_stage == "dns" else ["dns", "transport"])


def test_graphiti_spends_dns_and_transport_time_from_one_wall_deadline(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(graphiti, "time", type("Clock", (), {"monotonic": staticmethod(lambda: now[0])}))

    def resolver(host):
        now[0] += 3
        return ("1.1.1.1",)

    def transport(endpoint, tool, args, *, timeout_s):
        assert timeout_s == 2
        now[0] += timeout_s
        return {"facts": []}

    graph = GraphitiAdapter("https://graph.example", transport=transport, resolver=resolver, timeout_s=5)
    result = graph.query("facts", "limit")
    assert result.degraded and result.error == "deadline_exceeded"


@pytest.mark.parametrize("timeout", [True, 0, -1, float("inf"), float("nan"), "5"])
def test_graphiti_rejects_invalid_timeout_configuration(timeout):
    with pytest.raises(ValueError):
        GraphitiAdapter("https://graph.example", transport=lambda *args: {}, timeout_s=timeout)
