"""Targeted Wave 3B tests for Explainer runtime lifecycle, stream paging, delta sharing, and watch deliveries."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from mpexplainer.bundle import ExplainerBundle
from mpexplainer.engine import ExplainerEngine
from mpexplainer.runtime import ClaudeExplainRuntime, ExplainRuntimeConfig
from mpexplainer.stream import _COMPACT_BOUNDARY_CACHE, project_stream
from mpexplainer.tools_mcp import ExplainTools, ExplainToolsConfig


def test_short_page_projects_only_requested_slice_and_caches_compact_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Short-page reads only inspect native JSONL compact boundaries for turns on the page and reuse cached cuts."""
    _COMPACT_BOUNDARY_CACHE.clear()
    from mptranscripts.sessions import encode_project_dir
    import os

    sess_root = tmp_path / "projects"
    explain_cwd = tmp_path / "explain-cwd"
    explain_cwd.mkdir(parents=True)
    proj_dir = sess_root / encode_project_dir(os.path.realpath(explain_cwd))
    proj_dir.mkdir(parents=True)

    for idx in range(5):
        sid = f"sid-{idx}"
        rows = [
            {"type": "system", "subtype": "compact_boundary", "uuid": f"cb-{idx}"},
            {"type": "user", "uuid": f"u-{idx}", "parentUuid": f"cb-{idx}", "message": {"role": "user", "content": f"q{idx}"}},
            {"type": "assistant", "uuid": f"a-{idx}", "parentUuid": f"u-{idx}", "message": {"role": "assistant", "content": [{"type": "text", "text": f"ans{idx}"}]}},
        ]
        (proj_dir / f"{sid}.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    records = [
        {
            "event_id": f"t{idx}",
            "turn_id": f"t{idx}",
            "attempt_id": f"att-{idx}",
            "question": f"question {idx}",
            "answer": f"answer {idx}",
            "status": "completed",
            "created_at": float(idx + 1),
            "seq": idx + 1,
            "attempts": [{
                "attempt_id": f"att-{idx}",
                "version_num": 1,
                "session_id": f"sid-{idx}",
                "user_entry_uuid": f"u-{idx}",
                "assistant_entry_uuid": f"a-{idx}",
                "status": "done",
                "blocks": [{"type": "text", "text": f"answer {idx}"}],
                "created_at": float(idx + 1),
                "finished_at": float(idx + 1),
            }],
        }
        for idx in range(5)
    ]

    called_paths: list[str] = []
    import mpexplainer.stream as stream_mod

    orig_project = stream_mod.project_native_jsonl

    def _spy_project(path: Any) -> dict[str, Any]:
        called_paths.append(Path(path).name)
        return orig_project(path)

    monkeypatch.setattr(stream_mod, "project_native_jsonl", _spy_project)

    # Request only the last turn (2 events: t4:user and t4:assistant).
    page1 = project_stream(
        "main", records, excluded=set(), deleted=set(), note_drafts=[], remediation_drafts=[],
        offset=None, limit=2, sess_root=sess_root, explain_cwd=explain_cwd,
    )
    assert [e["id"] for e in page1["events"]] == ["compact:cb-4", "t4:user", "t4:assistant"]
    assert page1["events"][1]["compact_before"] is True
    assert (page1["offset"], page1["total"], page1["has_more_after"]) == (8, 10, False)
    assert called_paths == ["sid-4.jsonl"]

    # Second identical read reuses the immutable compact-boundary cache (zero JSONL re-parses).
    page2 = project_stream(
        "main", records, excluded=set(), deleted=set(), note_drafts=[], remediation_drafts=[],
        offset=None, limit=2, sess_root=sess_root, explain_cwd=explain_cwd,
    )
    assert page2 == page1
    assert called_paths == ["sid-4.jsonl"]


@pytest.mark.parametrize("eid", ["main", "compute"])
@pytest.mark.parametrize("trailing", [False, True])
def test_compact_boundaries_are_ordered_and_share_their_anchor_page(tmp_path: Path, eid: str, trailing: bool) -> None:
    from mpexplainer.native_jsonl import project_native_jsonl, session_jsonl_path

    path = Path(session_jsonl_path(tmp_path, tmp_path, "sid"))
    path.parent.mkdir()
    rows = [
        {"type": "user", "uuid": "u1", "message": {"content": "first"}},
        {"type": "assistant", "uuid": "a1", "parentUuid": "u1", "message": {"content": "reply one"}},
        {"type": "system", "subtype": "compact_boundary", "uuid": "c1", "logicalParentUuid": "a1"},
        {"type": "user", "uuid": "summary", "parentUuid": "c1", "isCompactSummary": True,
         "message": {"content": "private summary"}},
        {"type": "user", "uuid": "u2", "parentUuid": "summary", "message": {"content": "second"}},
        {"type": "assistant", "uuid": "a2", "parentUuid": "u2", "message": {"content": "reply two"}},
    ]
    if trailing:
        rows += [{"type": "compact_boundary", "uuid": "c2", "logicalParentUuid": "a2"},
                 {"type": "last-prompt", "leafUuid": "a2"}]
    path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    native = project_native_jsonl(path)
    assert native["compact_positions"] == [("c1", 1)] + ([("c2", 2)] if trailing else [])

    records = [{"turn_id": f"t{i}", "question": text, "created_at": i, "attempts": [
        {"session_id": "sid", "user_entry_uuid": f"u{i}", "assistant_entry_uuid": f"a{i}", "status": "done"},
    ]} for i, text in enumerate(("first", "second"), 1)]

    def page(offset: int | None, limit: int, query: str = "") -> dict[str, Any]:
        return project_stream(eid, records, excluded=set(), deleted=set(), note_drafts=[], remediation_drafts=[],
                              offset=offset, limit=limit, query=query, sess_root=tmp_path, explain_cwd=tmp_path)

    expected = ["t1:user", "t1:assistant", "compact:c1", "t2:user", "t2:assistant"]
    if trailing:
        expected.append("compact:c2")
    assert [e["id"] for e in page(None, 4)["events"]] == expected
    assert [e["id"] for n in range(4) for e in page(n, 1)["events"]] == expected
    assert [e["id"] for e in page(None, 2)["events"]] == expected[2:]
    assert page(None, 2, "compact")["hits"] == []
    assert all(set(e) == {"role", "id", "ts"} for e in page(None, 4)["events"] if e["role"] == "compaction_boundary")


def test_runtime_live_delta_reuses_unchanged_public_block_dicts(tmp_path: Path) -> None:
    """Streaming deltas only allocate a fresh public dict for the mutated block, keeping earlier blocks intact."""
    emitted: list[list[dict[str, Any]]] = []
    cfg = ExplainRuntimeConfig(workspace_root=tmp_path, cache_dir=tmp_path / "cache")
    rt = ClaudeExplainRuntime(
        cfg,
        on_event=lambda ev: emitted.append(ev["blocks"]) if ev.get("type") == "explain_live_delta" else None,
    )
    rt._handle_stream_event({
        "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "step1"}},
    })
    rt._handle_stream_event({
        "event": {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": "hello"}},
    })
    first_thinking_block = emitted[-1][0]
    rt._handle_stream_event({
        "event": {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": " world"}},
    })
    assert emitted[-1][0] is first_thinking_block
    assert emitted[-1][1]["text"] == "hello world"


def test_runtime_stale_idle_reaper_generation_is_inert(tmp_path: Path) -> None:
    """A stale idle-reaper coroutine with an outdated idle generation cannot recycle a restarted child."""
    async def _run() -> None:
        cfg = ExplainRuntimeConfig(workspace_root=tmp_path, cache_dir=tmp_path / "cache", idle_timeout_s=0.02)
        rt = ClaudeExplainRuntime(cfg)

        class _DummyProc:
            returncode = None
            pid = 999999

        rt._proc = _DummyProc()
        rt._generation = 2
        rt._idle_gen = 5
        rt._last_activity_at = 0.01

        recycled: list[bool] = []

        async def _spy_recycle(*, wait_seconds: float = 10.0) -> dict[str, Any]:
            recycled.append(True)
            return {"ok": True, "recycled": True}

        rt.recycle = _spy_recycle  # type: ignore[method-assign]
        # Invoke with stale idle_gen=4 (current is 5): must exit immediately without recycling.
        await rt._idle_reaper_loop(idle_gen=4, child_gen=2)
        # Invoke with stale child_gen=1 (current is 2): must exit immediately without recycling.
        await rt._idle_reaper_loop(idle_gen=5, child_gen=1)
        assert recycled == []

    asyncio.run(_run())


def test_tools_mcp_rejects_malformed_exclusion_ledger(tmp_path: Path) -> None:
    """ExplainToolsService fails closed instead of widening history access if excluded_turns is malformed."""
    state_file = tmp_path / "explainer-state.json"
    state_file.write_text(json.dumps({
        "excluded_turns": {"main": "not-a-list"},
        "deleted_turns": {},
        "sessions": {"main": [{"turn_id": "t1", "question": "secret", "answer": "hidden"}]},
    }), encoding="utf-8")
    svc = ExplainTools(ExplainToolsConfig(workspace_root=tmp_path, cache_dir=tmp_path, state_file=state_file))
    with pytest.raises(ValueError, match="malformed excluded_turns"):
        svc.read_explain_history()


def test_explain_deliveries_snapshot_policy_and_queued_cancel_helper(tmp_path: Path) -> None:
    """explain_deliveries honors cursorless vs resumed policy and _settle_queued_cancel commits canceled state."""
    async def _run() -> None:
        engine = ExplainerEngine(tmp_path / "explainer.sqlite3")
        bundle = ExplainerBundle(engine, state_file=tmp_path / "explainer-state.json")
        try:
            job = engine.start_job("t-cancel")
            rec = {"turn_id": "t-cancel", "event_id": "t-cancel", "status": "running", "question": "q", "answer": ""}
            bundle._open_attempt(rec, job, model_alias="opus", effort="xhigh")
            bundle._sessions["main"] = [rec]
            snap = await bundle._settle_queued_cancel(
                job, rec, eid="main", turn_id="t-cancel", kind="ask", source_sid="",
            )
            assert snap["status"] == "canceled"
            assert rec["status"] == "canceled"
            assert engine.get_job(job.attempt_id).status == "canceled"

            sub = engine.subscribe(after_seq=None)
            try:
                gen = bundle.explain_deliveries(
                    sub, timeout_s=1.0, include_initial_snapshot=True,
                    only_tracked_jobs=True, include_refresh_marker=True,
                )
                first_kind, first_ev = await anext(gen)
                assert first_kind == "event"
                assert first_ev.event == "watch_sync"
                second_kind, frames = await anext(gen)
                assert second_kind == "snapshot"
                types = [f["type"] for f in frames]
                assert "explain_stream_refresh" in types
                assert "explain_job" in types
                await gen.aclose()
            finally:
                sub.close()
        finally:
            bundle.close()

    asyncio.run(_run())
