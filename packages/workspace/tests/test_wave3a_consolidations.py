"""Wave 3A regression tests for event-loop, concurrency, and efficiency fixes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from mpcore.process import ProcessResult
from mpdocuments.translation import TranslationCacheStore
from mptranscripts.sessions import SessionLocator
from mptranscripts.store import TranscriptStore
from mptranscripts.view import TranscriptView
from mpworkspace.config import WorkspaceConfig
from mpworkspace.files import UploadSession
from mpworkspace.proxy.code_owner import CodeOwnerService
from mpworkspace.terminal import TerminalService
from mpworkspace.tmux_ops import TmuxWorkspaceOps


def test_upload_session_abort_after_publish_does_not_unlink_destination(tmp_path: Path) -> None:
    """Single terminal owner: late abort after publish must never unlink the published file."""
    session = UploadSession(tmp_path, tmp_path, "report.txt")
    session.write(b"hello world")
    receipt = session.publish()
    dest = Path(receipt["path"])
    assert dest.is_file() and dest.read_bytes() == b"hello world"
    session.abort()
    assert dest.is_file() and dest.read_bytes() == b"hello world"


def test_code_owner_handover_generation_fence_blocks_stale_eviction(tmp_path: Path) -> None:
    """In an A->B->C takeover race, B's stale generation cannot drop C's sockets."""
    owner = CodeOwnerService(tmp_path / "owner.json", handover_wait_s=0.1, handover_settle_s=0.01)

    class _FakeSocket:
        def __init__(self) -> None:
            self.closed = False

        def close(self, code: int = 1000, reason: str = "") -> None:
            self.closed = True

    sock_c = _FakeSocket()
    owner.claim("instaaaa")
    gen_b = owner.claim("instbbbb", drop_previous=False)["generation"]
    owner.claim("instcccc", drop_previous=False)
    owner.register_socket("instcccc", sock_c)  # type: ignore[arg-type]

    # B's stale generation must not drop C's socket or read snapshot.
    assert owner.drop_sockets("instbbbb", expected_generation=gen_b) == 0
    assert sock_c.closed is False
    assert owner.claim_snapshot("instbbbb", expected_generation=gen_b) is None


def test_tmux_subscribe_windows_watch_never_runs_sync_list_windows_on_loop(tmp_path: Path) -> None:
    """subscribe_windows_watch on a running loop must not execute synchronous tmux I/O."""
    calls: list[list[str]] = []

    def runner(argv):
        calls.append(list(argv))
        return ProcessResult(argv=list(argv), returncode=0, stdout=b"1\t1\t0\tcode\t\t0\t\t\n",
                             stderr=b"", timed_out=False, duration_ms=1.0)

    cfg = WorkspaceConfig(docs_root=tmp_path, state_dir=tmp_path, cache_dir=tmp_path / "c", use_tmux=True)
    ops = TmuxWorkspaceOps(cfg, TerminalService(cfg), runner=runner, tmux_enabled=True)

    async def check() -> None:
        loop = asyncio.get_running_loop()
        sub1, rel1 = ops.subscribe_windows_watch(loop=loop)
        assert calls == [], "subscribe_windows_watch must not invoke tmux synchronously on the event loop"
        rel1()
        # Re-subscribing increments generation; calling stale rel1 again must not affect gen 2.
        sub2, rel2 = ops.subscribe_windows_watch(loop=loop)
        rel1()
        assert ops._watch_subs == 1
        rel2()
        assert ops._watch_subs == 0
        sub1.close()
        sub2.close()

    asyncio.run(check())
    ops.close()


def test_transcript_index_reads_file_outside_sqlite_transaction_and_view_resets_metadata(tmp_path: Path) -> None:
    """TranscriptStore decodes JSONL outside BEGIN IMMEDIATE; TranscriptView clears titles on reset."""
    projects = tmp_path / "projects"
    proj = projects / "-tmp-demo"
    proj.mkdir(parents=True)
    sid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    jsonl = proj / f"{sid}.jsonl"
    jsonl.write_text(
        json.dumps({"type": "user", "uuid": "u1", "cwd": "/tmp/demo", "message": {"content": "hello"}}) + "\n"
        + json.dumps({"type": "custom-title", "customTitle": "Old Title"}) + "\n",
        encoding="utf-8",
    )

    assets_dir = tmp_path / "assets"
    assets_dir.mkdir()
    store = TranscriptStore(tmp_path / "tr.sqlite3", assets_dir, locator=SessionLocator(projects))
    in_tx = False
    read_during_tx = False
    real_tx = store._store.transaction

    def wrapped_tx(fn):
        nonlocal in_tx
        in_tx = True
        try:
            return real_tx(fn)
        finally:
            in_tx = False

    import mptranscripts.store as store_mod
    real_scan = store_mod._scan_jsonl

    def spy_scan(*args, **kwargs):
        nonlocal read_during_tx
        if in_tx:
            read_during_tx = True
        return real_scan(*args, **kwargs)

    store._store.transaction = wrapped_tx  # type: ignore[method-assign]
    store_mod._scan_jsonl = spy_scan  # type: ignore[assignment]
    try:
        assert store.refresh(sid) is True
        assert read_during_tx is False, "_scan_jsonl must run outside SqliteStore.transaction"
    finally:
        store_mod._scan_jsonl = real_scan  # type: ignore[assignment]
        store.close()

    view = TranscriptView(SessionLocator(projects), tmp_path / "assets")
    page1 = view.get_turns(sid)
    assert page1 is not None and page1["session"]["title"] == "Old Title"
    # Truncate/replace file without customTitle -> reset must clear stale custom_title.
    jsonl.write_text(
        json.dumps({"type": "user", "uuid": "u2", "cwd": "/tmp/demo", "message": {"content": "fresh"}}) + "\n",
        encoding="utf-8",
    )
    page2 = view.get_turns(sid)
    assert page2 is not None and page2["session"]["title"] != "Old Title"


def test_translation_sweep_fences_scope_refreshed_during_exists_probe(tmp_path: Path) -> None:
    """sweep_missing_sources must not delete a scope refreshed between observing and deleting."""
    now = [1000.0]
    cache = TranslationCacheStore(tmp_path / "tr.sqlite3", clock=lambda: now[0])
    cache.put_many([("doc.pdf", "k1", '{"v":1,"s2v":1,"zh":"a"}')])

    def exists_with_concurrent_refresh(scope: str) -> bool:
        now[0] = 2000.0
        cache.put_many([(scope, "k1", '{"v":2,"s2v":1,"zh":"b"}')])
        return False

    assert cache.sweep_missing_sources(exists_with_concurrent_refresh) == 0
    assert cache.get_many("doc.pdf", ["k1"]) == {"k1": '{"v":2,"s2v":1,"zh":"b"}'}
    cache.close()
