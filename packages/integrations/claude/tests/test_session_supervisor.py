"""Session supervisor: identity, entry, handoff gates, transactions and attach verdicts (in-process fakes)."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

import mpclaude.handoff_recovery as recovery
import mpclaude.session_supervisor_attach as attach_module
import mpclaude.session_supervisor_state as state_module
from mpclaude.session_supervisor_claude import ClaudeCLI, binary_version, workspace_untrusted
from mpclaude.session_supervisor_state import (
    ATTESTED_DIR, INVENTORY_FIELDS, SessionError, attested_versions, at_least, finished, pending_question,
    private_write, read_object, version_tuple, write_attestation,
)
from mpclaude.session_supervisor_status import close_message

from test_session_supervisor_fakes import NEW, OLD, UNATTESTED, UNKNOWN, Harness, h  # noqa: F401  (fixture)


def test_read_object_distinguishes_absent_invalid_and_unreadable(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    assert read_object(path) is None
    for data, reason in [(b"{", "state_unreadable"), (b"\xff", "state_unreadable"),
                         (b"[]", "state_invalid"), (b"null", "state_invalid")]:
        path.write_bytes(data)
        with pytest.raises(SessionError, match=f"^{reason}$"):
            read_object(path)
    path.write_text('{"ready": true}')
    assert read_object(path) == {"ready": True}
    link = tmp_path / "link.json"
    link.symlink_to(path)
    with pytest.raises(SessionError, match="^state_symlink_refused$"):
        read_object(link)

    def denied(*args, **kwargs):
        raise PermissionError("private error detail")

    monkeypatch.setattr(Path, "read_text", denied)
    with pytest.raises(SessionError, match="^state_unreadable$"):
        read_object(path)


# Entry ---------------------------------------------------------------------------------

def test_new_uses_official_id_not_requested_uuid(h: Harness) -> None:
    requested = str(uuid.uuid4())
    result = h.manager.enter("new", requested)
    assert result["sessionId"] != requested
    assert h.cli.calls == [["--bg"]]
    assert read_object(h.manager.root / "launch.json")["actual_session_id"] == result["sessionId"]


def test_live_background_attaches_without_resume_or_respawn(h: Harness) -> None:
    row = h.cli.add()
    assert h.manager.enter("resume", row["sessionId"])["id"] == row["id"]
    assert h.cli.calls == []


def test_interactive_session_cannot_be_stolen(h: Harness) -> None:
    row = h.cli.add(kind="interactive")
    with pytest.raises(SessionError, match="own_bg_handoff"):
        h.manager.enter("resume", row["sessionId"])
    assert h.cli.calls == []


def test_saved_session_must_resume_exactly_not_fork(h: Harness) -> None:
    sid = str(uuid.uuid4())
    h.cli.fork_resume = True
    with pytest.raises(SessionError, match="resume_created_copy"):
        h.manager.enter("resume", sid)
    assert h.cli.calls == [["--bg", "--resume", sid]]
    assert read_object(h.manager.root / "launch.json")["phase"] == "forked_instead_of_resumed"


def test_failed_launch_does_not_block_the_next_one(h: Harness) -> None:
    h.cli.fail = True
    with pytest.raises(SessionError):
        h.manager.enter("new")
    h.cli.fail = False
    assert h.manager.enter("new")["kind"] == "background"
    assert h.cli.calls == [["--bg"], ["--bg"]]


def test_resume_after_unconfirmed_launch_attaches_instead_of_launching_again(h: Harness) -> None:
    sid = str(uuid.uuid4())
    h.cli.lose_launch_ack = True
    with pytest.raises(SessionError):
        h.manager.enter("resume", sid)
    assert h.manager.enter("resume", sid)["sessionId"] == sid
    assert h.cli.calls == [["--bg", "--resume", sid]]


def test_finished_history_rows_do_not_block_resume(h: Harness) -> None:
    old = h.cli.add()
    old["state"], old["pid"] = "done", None
    again = h.cli.add()
    again.update(sessionId=old["sessionId"], state="failed", pid=None)
    assert h.manager.enter("resume", old["sessionId"])["sessionId"] == old["sessionId"]
    assert h.cli.calls == [["--bg", "--resume", old["sessionId"]]]


def _prompt(body: str) -> subprocess.Popen[bytes]:
    # Stands in for the official interactive CLI in the pane.
    return subprocess.Popen([sys.executable, "-c", body])


def test_untrusted_folder_gets_the_official_prompt_then_the_background_session(h: Harness) -> None:
    marker = h.root / "trusted"
    h.cli.untrusted = marker
    with pytest.raises(SessionError) as caught:
        h.manager.enter("new")
    assert workspace_untrusted(caught.value)
    assert h.cli.rows == []
    proc = _prompt(f"import pathlib,time;time.sleep(.3);pathlib.Path({str(marker)!r}).touch();time.sleep(60)")
    try:
        h.manager.trust_poll = .05
        row = h.manager.enter_after_trust_prompt("new", None, lambda: proc)
        assert row["kind"] == "background" and len(h.cli.rows) == 1
        # The prompt is the means, not the session: stopped once the session exists.
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_declined_trust_reports_the_refusal_instead_of_hanging(h: Harness) -> None:
    h.cli.untrusted = h.root / "never"
    h.manager.trust_poll = .05
    proc = _prompt("pass")
    with pytest.raises(SessionError) as caught:
        h.manager.enter_after_trust_prompt("new", None, lambda: proc)
    assert workspace_untrusted(caught.value)
    assert "not trusted" in caught.value.detail
    assert h.cli.rows == []


def test_other_refusals_are_not_taken_for_untrusted() -> None:
    assert not workspace_untrusted(SessionError("cli_failed:--bg", "some other refusal"))
    assert not workspace_untrusted(SessionError("cli_failed:--bg"))
    assert not workspace_untrusted(SessionError("cli_failed:agents", "Workspace not trusted."))


def test_cli_failure_keeps_what_the_cli_said(tmp_path: Path) -> None:
    tool = tmp_path / "refuses"
    tool.write_text('#!/bin/sh\necho noise >&2\necho "Workspace not trusted. Run it." >&2\nexit 1\n')
    tool.chmod(0o700)
    with pytest.raises(SessionError) as caught:
        ClaudeCLI(tool).run(["--bg"])
    assert str(caught.value) == "cli_failed:--bg"
    assert caught.value.detail == "Workspace not trusted. Run it."
    assert workspace_untrusted(caught.value)


def test_concurrent_enters_serialize_instead_of_failing(h: Harness) -> None:
    second = h.controller()
    entered = threading.Event()

    def hold() -> None:
        with h.manager.lock():
            entered.set()
            time.sleep(.5)

    holder = threading.Thread(target=hold)
    holder.start()
    entered.wait(3)
    started = time.monotonic()
    assert second.enter("new")["kind"] == "background"
    assert time.monotonic() - started >= .3
    holder.join()


def test_conflicting_controller_gives_up_at_its_bound(h: Harness) -> None:
    row = h.cli.add()
    other = h.controller()
    other.lock_wait = .3
    with h.manager.lock(), pytest.raises(SessionError, match="another_session_controller"):
        other.bump(row["id"])
    assert h.cli.calls == []


# Read-only decisions -------------------------------------------------------------------

def test_read_only_scan_never_respawns_even_idle(h: Harness) -> None:
    h.cli.add()
    h.cli.add(kind="interactive")
    rows = h.manager.inspect()
    assert h.cli.calls == []
    assert rows[0]["decision"] == "eligible_for_explicit_handoff"
    assert rows[1]["decision"] == "defer"
    saved = h.manager.root / "pending.json"
    assert "DO_NOT_COPY" not in saved.read_text()
    assert saved.stat().st_mode & 0o777 == 0o600


def test_detached_record_without_process_is_not_pending(h: Harness) -> None:
    row = h.cli.add()
    row["pid"], row["state"] = None, "blocked"
    assert h.manager.inspect()[0]["decision"] == "not_running"
    with pytest.raises(SessionError, match="running_worker_pid_unknown"):
        h.manager.bump(row["id"])
    assert h.cli.calls == []


def test_dead_or_foreign_worker_pid_is_unknown_not_eligible(h: Harness) -> None:
    row = h.cli.add()
    del h.cli.executables[row["pid"]]
    with pytest.raises(SessionError, match="worker_executable_unknown"):
        h.manager.bump(row["id"])
    assert h.manager.inspect()[0]["decision"] == "defer"
    assert h.cli.calls == []


def test_only_claude_binaries_are_asked_for_a_version() -> None:
    # A reused pid may now be another program; never execute it to find out.
    with pytest.raises(SessionError, match="worker_executable_not_claude"):
        binary_version("/usr/bin/true", {}, None)


def test_unparseable_version_never_means_newest() -> None:
    with pytest.raises(SessionError):
        version_tuple("invalid")
    assert version_tuple("2.1.287") > version_tuple("2.1.30")
    assert not at_least("invalid", "2.1.288")


def test_done_state_with_live_worker_is_a_live_session(h: Harness) -> None:
    row = h.cli.add(status="busy")
    row["state"] = "done"
    assert not finished(row)
    assert h.manager.enter("resume", row["sessionId"])["id"] == row["id"]
    assert h.cli.calls == []
    assert h.manager.inspect()[0]["decision"] == "eligible_for_explicit_handoff"
    assert h.manager.bump(row["id"])["phase"] == "completed"
    gone = h.cli.add()
    gone["state"], gone["pid"] = "done", None
    assert finished(gone)
    idle = h.cli.add()
    idle["state"], idle["pid"] = "blocked", None
    assert not finished(idle)


# Attestation ---------------------------------------------------------------------------

def test_attestation_is_the_probe_record_not_code(h: Harness) -> None:
    assert attested_versions(h.base) == frozenset({(2, 1, 287)})
    row = h.cli.add()
    (h.base / ATTESTED_DIR / f"{OLD}.json").unlink()
    fresh = h.controller()
    assert fresh.known == frozenset()
    with pytest.raises(SessionError, match="task_inventory_version_unattested"):
        fresh.bump(row["id"])
    assert h.cli.calls == []
    # A record is trusted only when its name, version and relied-upon fields agree.
    private_write(h.base / ATTESTED_DIR / "2.1.300.json", {"version": "2.1.301", "inventory_fields": INVENTORY_FIELDS})
    private_write(h.base / ATTESTED_DIR / "2.1.302.json", {"version": "2.1.302", "inventory_fields": {"tasks": "str"}})
    private_write(h.base / ATTESTED_DIR / "2.1.303.json", {"version": "2.1.303", "inventory_fields": INVENTORY_FIELDS})
    assert attested_versions(h.base) == frozenset({(2, 1, 303)})
    with pytest.raises(SessionError, match="inventory_shape_changed"):
        write_attestation(h.base, "2.1.304", {}, {"tasks": "int", "queued": "int", "kinds": "dict"})
    assert (h.base / ATTESTED_DIR / "2.1.303.json").stat().st_mode & 0o777 == 0o600


def test_inventory_schema_anchor_is_the_live_writer_not_the_file(h: Harness) -> None:
    # The file still says 2.1.287 because a respawn never rewrites cliVersion.
    row = h.cli.add(version=UNATTESTED)
    with pytest.raises(SessionError, match="task_inventory_version_unattested"):
        h.manager.bump(row["id"])
    assert h.cli.calls == []
    decision = h.manager.inspect()[0]
    assert (decision["decision"], decision["running_version"]) == ("defer", UNATTESTED)
    assert h.cli.version_lookups == [h.bins[UNATTESTED]]


# Handoff -------------------------------------------------------------------------------

def test_known_shell_respawns_once_and_checks_executable_pid_and_sid(h: Harness) -> None:
    row = h.cli.add()
    old_pid = row["pid"]
    result = h.manager.bump(row["id"])
    assert h.cli.calls == [["respawn", row["id"]]] and h.cli.daemon_replacements == 1
    assert result["phase"] == "completed"
    assert result["old_pid"] == old_pid and result["new_pid"] == h.cli.rows[0]["pid"] != old_pid
    assert (result["old_executable"], result["new_executable"]) == (h.bins[OLD], h.bins[NEW])
    assert (result["old_version"], result["new_version"], result["target_version"]) == (OLD, NEW, NEW)
    assert result["supervisor_version"] == NEW and result["session_id"] == row["sessionId"]
    assert "DO_NOT_COPY" not in json.dumps(result)
    # The file's cliVersion is stale by design and must not be the verdict.
    assert h.state(row)["cliVersion"] == OLD


def test_daemon_already_on_target_is_kept(h: Harness) -> None:
    h.cli.daemon_state = {"version": NEW, "pid": "60", "binary": h.bins[NEW]}
    h.cli.executables[60] = h.bins[NEW]
    result = h.manager.bump(h.cli.add()["id"])
    assert h.cli.daemon_replacements == 0 and result["new_executable"] == h.bins[NEW]


def test_absent_daemon_is_started_by_the_respawn_client(h: Harness) -> None:
    h.cli.daemon_state = None
    row = h.cli.add()
    assert h.manager.bump(row["id"])["new_executable"] == h.bins[NEW]
    assert h.cli.calls == [["respawn", row["id"]]]


def test_worker_lost_in_supervisor_handoff_is_reported_not_replayed(h: Harness) -> None:
    row = h.cli.add()
    h.cli.lose_workers_on_handoff = True
    with pytest.raises(SessionError, match="handoff_unverified_do_not_replay"):
        h.manager.bump(row["id"])
    assert h.cli.calls == [["respawn", row["id"]]]
    assert read_object(h.manager.root / f"{row['id']}.json")["phase"] == "respawning"
    # Do-not-replay: the next bump only re-verifies the open transaction.
    with pytest.raises(SessionError, match="handoff_unverified_do_not_replay"):
        h.manager.bump(row["id"])
    assert h.cli.mutations == 1


def test_lost_ack_is_verified_without_second_respawn(h: Harness) -> None:
    row = h.cli.add()
    h.cli.lose_ack = True
    with pytest.raises(SessionError, match="timeout"):
        h.manager.bump(row["id"])
    assert h.manager.bump(row["id"])["phase"] == "completed"
    assert h.cli.mutations == 1


def test_daemon_newer_than_target_is_never_downgraded(h: Harness) -> None:
    h.cli.daemon_state = {"version": "2.1.300", "pid": "60", "binary": h.bins[UNKNOWN]}
    h.cli.executables[60] = h.bins[UNKNOWN]
    with pytest.raises(SessionError, match="daemon_newer_than_target"):
        h.manager.bump(h.cli.add()["id"])
    assert h.cli.calls == []


def test_worker_already_on_target_version_is_not_respawned(h: Harness) -> None:
    row = h.cli.add(version=NEW)
    with pytest.raises(SessionError, match="worker_already_on_target_version"):
        h.manager.bump(row["id"])
    assert h.cli.calls == []
    assert h.manager.inspect()[0]["decision"] == "current"


def test_worker_newer_than_installed_is_current_and_never_downgraded(h: Harness) -> None:
    row = h.cli.add(version=UNKNOWN)
    assert h.manager.inspect()[0]["decision"] == "current"
    with pytest.raises(SessionError, match="worker_newer_than_target"):
        h.manager.bump(row["id"])
    assert h.cli.calls == []


def test_disabled_handoff_not_overridden(h: Harness) -> None:
    row = h.cli.add()
    h.cli.env["CLAUDE_DISABLE_ADOPT"] = "1"
    with pytest.raises(SessionError, match="disabled"):
        h.manager.bump(row["id"])
    del h.cli.env["CLAUDE_DISABLE_ADOPT"]
    private_write(h.config / "settings.json", {"env": {"CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF": "1"}})
    with pytest.raises(SessionError, match="disabled"):
        h.manager.bump(row["id"])
    assert h.cli.calls == []


def test_changed_before_respawn_is_not_killed(h: Harness) -> None:
    row = h.cli.add()
    h.cli.change_on = 2
    with pytest.raises(SessionError, match="changed_before_handoff"):
        h.manager.bump(row["id"])
    assert h.cli.calls == [] and h.cli.mutations == 0


def test_verify_waits_out_the_stopped_transient(h: Harness) -> None:
    row = h.cli.add()
    h.manager.timeout = 3
    h.cli.daemon_state = {"version": NEW, "pid": "60", "binary": h.bins[NEW]}
    state = {"phase": "respawning", "job_id": row["id"], "session_id": row["sessionId"], "old_pid": row["pid"],
             "target_version": NEW, "target_binary": h.bins[NEW]}
    old = row["pid"]
    row["state"], row["pid"] = "stopped", None

    def claim() -> None:
        time.sleep(.4)
        h.cli.executables[old + 9] = h.bins[NEW]
        row["state"], row["pid"] = "blocked", old + 9

    threading.Thread(target=claim).start()
    assert h.manager.verify(state, h.manager.root / f"{row['id']}.json")["phase"] == "completed"


def test_respawn_outside_the_anchor_runs_inside_the_anchored_tmux(h: Harness) -> None:
    row = h.cli.add()
    h.route = "tmux"
    assert h.manager.bump(row["id"])["phase"] == "completed"
    run = h.host.shell_runs[0]
    assert run["argv"][:3] == ["env", "CLAUDE_CONFIG_DIR=" + str(h.config), h.cli.bins[NEW]]
    assert run["argv"][3:] == ["respawn", row["id"]] and run["stderr_to_stdout"]
    assert h.cli.calls == [["respawn", row["id"]]] and h.manager.warnings == set()


def test_respawn_with_no_anchored_place_to_run_says_so(h: Harness) -> None:
    h.route = "unanchored"
    assert h.manager.bump(h.cli.add()["id"])["phase"] == "completed"
    assert h.manager.warnings == {"supervisor_not_anchored"}


def test_route_follows_the_anchor_of_the_tmux_tree(h: Harness) -> None:
    del h.manager.anchor_route
    me = 4242
    h.cli.charged[__import__("os").getpid()] = me
    cases = [(set(), None, "direct"), ({500}, 500, "tmux"), ({me, 500}, me, "direct"), ({me}, None, "direct"),
             ({500}, None, "unanchored")]
    for anchors, tree, want in cases:
        h.host.anchors, h.host.tree = anchors, tree
        assert h.manager.anchor_route() == want, (anchors, tree)


# Inventory gates -----------------------------------------------------------------------

def test_monitors_workflows_subagents_and_unknown_work_defer(h: Harness) -> None:
    for kind in ("monitor", "monitor_ws", "local_agent", "dynamic_workflow", "session_cron", "mcp_task", "unknown"):
        h.cli.rows = []
        row = h.cli.add(kinds=[kind])
        with pytest.raises(SessionError):
            h.manager.bump(row["id"])
    assert h.cli.calls == []


def test_rest_of_the_inflight_schema_decides_too(h: Harness) -> None:
    for extra, reason in (({"wake": {"fires": 0}}, "scheduled_wakeup"), ({"drainableMonitors": 1}, "task_inventory_inconsistent"),
                          ({"drainableMonitors": -1}, "task_inventory_invalid"), ({"pending": 1}, "shape_unknown")):
        h.cli.rows = []
        row = h.cli.add()
        state = h.state(row)
        state["inFlight"].update(extra)
        h.save(row, state)
        with pytest.raises(SessionError, match=reason):
            h.manager.bump(row["id"])
    assert h.cli.calls == []
    # drainableMonitors 0 is written while no monitor runs.
    h.cli.rows = []
    row = h.cli.add()
    state = h.state(row)
    state["inFlight"]["drainableMonitors"] = 0
    h.save(row, state)
    assert h.manager.bump(row["id"])["phase"] == "completed"


def test_nested_shell_is_not_top_level_shell(h: Harness) -> None:
    row = h.cli.add()
    state = h.state(row)
    state["children"] = [{"id": "child"}]
    h.save(row, state)
    with pytest.raises(SessionError, match="nested_work"):
        h.manager.bump(row["id"])
    assert h.cli.calls == []


def test_missing_inventory_and_invalid_counts_fail_closed(h: Harness) -> None:
    for edit in ({"inFlight": None}, {"inFlight": {"tasks": False, "queued": 0, "kinds": []}}, {"fan": None}):
        h.cli.rows = []
        row = h.cli.add()
        state = h.state(row)
        state.update(edit)
        h.save(row, state)
        with pytest.raises(SessionError):
            h.manager.bump(row["id"])
    assert h.cli.calls == []


def test_busy_or_queued_input_is_not_idle(h: Harness) -> None:
    row = h.cli.add(status="busy")
    state = h.state(row)
    state["tempo"] = "active"
    h.save(row, state)
    with pytest.raises(SessionError):
        h.manager.bump(row["id"])
    state = h.state(row)
    state["tempo"] = "idle"
    state["inFlight"]["queued"] = 1
    h.save(row, state)
    with pytest.raises(SessionError, match="queued_input_pending"):
        h.manager.bump(row["id"])
    assert h.cli.calls == []


def test_queued_count_on_an_idle_session_is_stale_and_does_not_hold_the_handoff(h: Harness) -> None:
    row = h.cli.add(tasks=0, kinds=[])
    state = h.state(row)
    state["inFlight"]["queued"] = 1
    h.save(row, state)
    assert h.manager.bump(row["id"])["phase"] == "completed"
    assert h.cli.calls == [["respawn", row["id"]]]


def test_settled_queue_on_a_shell_busy_session_does_not_hold_the_handoff(h: Harness) -> None:
    row = h.cli.add(status="busy")
    state = h.state(row)
    state.update(tempo="idle", updatedAt="2026-10-21T22:49:37.222Z")
    state["inFlight"]["queued"] = 1
    h.save(row, state)
    assert h.manager.bump(row["id"])["phase"] == "completed"


def test_fresh_queue_on_a_shell_busy_session_still_waits(h: Harness) -> None:
    row = h.cli.add(status="busy")
    state = h.state(row)
    state.update(tempo="idle", updatedAt=datetime.now(timezone.utc).isoformat())
    state["inFlight"]["queued"] = 1
    h.save(row, state)
    with pytest.raises(SessionError, match="queued_input_pending"):
        h.manager.bump(row["id"])
    assert h.cli.calls == []


def test_public_busy_with_idle_shell_only_turn_is_transferable(h: Harness) -> None:
    row = h.cli.add(status="busy")
    assert h.manager.bump(row["id"])["phase"] == "completed"


def test_unexplained_busy_or_waiting_status_is_not_transferable(h: Harness) -> None:
    row = h.cli.add(status="busy", tasks=0, kinds=[])
    with pytest.raises(SessionError):
        h.manager.bump(row["id"])
    row["status"] = "waiting"
    with pytest.raises(SessionError):
        h.manager.bump(row["id"])
    assert h.cli.calls == []


def test_idle_sessions_measured_shapes_are_transferable(h: Harness) -> None:
    never = h.cli.add(tasks=0, kinds=[])
    s = h.state(never)
    s.update(tempo="blocked", inFlight=None, fan=None)
    h.save(never, s)
    after_turn = h.cli.add(tasks=0, kinds=[])
    s = h.state(after_turn)
    s["fan"] = None
    h.save(after_turn, s)
    waiting = h.cli.add(tasks=0, kinds=[])
    s = h.state(waiting)
    s["tempo"] = "blocked"
    h.save(waiting, s)
    decisions = {r["job_id"]: (r["decision"], r["reason"]) for r in h.manager.inspect()}
    assert decisions[never["id"]][0] == decisions[after_turn["id"]][0] == "eligible_for_explicit_handoff"
    # Blocked without a readable transcript: an answer may be open, so it waits.
    assert decisions[waiting["id"]] == ("defer", "awaiting_user_answer")


def test_finished_entries_in_fan_do_not_block_an_idle_session(h: Harness) -> None:
    row = h.cli.add(tasks=0, kinds=[])
    s = h.state(row)
    s["fan"] = [{"id": "a", "kind": "shell"}, {"id": "b", "kind": "shell"}, {"id": "c", "kind": "shell"},
                {"id": "d", "kind": "monitor"}]
    h.save(row, s)
    assert h.manager.inspect()[0]["decision"] == "eligible_for_explicit_handoff"
    live = h.cli.add(tasks=1)
    s = h.state(live)
    s["fan"] += [{"id": "old", "kind": "monitor"}]
    h.save(live, s)
    mon = h.cli.add(tasks=1, kinds=["monitor"])
    decisions = {r["job_id"]: (r["decision"], r["reason"]) for r in h.manager.inspect()}
    assert decisions[live["id"]][0] == "eligible_for_explicit_handoff"
    assert decisions[mon["id"]] == ("defer", "monitor_live_inventory_inconsistent")
    ghost = h.cli.add(tasks=2)
    s = h.state(ghost)
    s["fan"] = s["fan"][:1]
    h.save(ghost, s)
    assert {r["job_id"]: r["reason"] for r in h.manager.inspect()}[ghost["id"]] == "task_inventory_inconsistent"


# Pending question ----------------------------------------------------------------------

def _said(stop: str, *blocks: dict) -> dict:
    return {"type": "assistant", "message": {"stop_reason": stop, "content": list(blocks)}}


@pytest.mark.parametrize(("entries", "expected"), [
    ([{"type": "user", "message": {"content": "hi"}}, _said("end_turn", {"type": "text", "text": "hello"})], None),
    ([{"type": "user", "message": {"content": "go"}},
      {"type": "assistant", "isApiErrorMessage": True,
       "message": {"stop_reason": "stop_sequence", "model": "<synthetic>", "content": [{"type": "text", "text": "400"}]}}],
     None),
    ([_said("tool_use", {"type": "tool_use", "id": "c1", "name": "Bash"}),
      {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "c1", "content": "ok"}]}},
      _said("end_turn", {"type": "text", "text": "all done"})], None),
    ([_said("tool_use", {"type": "tool_use", "id": "c2", "name": "Bash"}),
      {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "c2", "content": "bg"}]}},
      _said("end_turn", {"type": "text", "text": "started"}),
      {"type": "user", "origin": {"kind": "task-notification"}, "message": {"content": "<task-notification/>"}},
      {"type": "user", "isMeta": True, "message": {"content": "[meta]"}}], None),
    ([_said("tool_use", {"type": "tool_use", "id": "c3", "name": "AskUserQuestion"}),
      {"type": "user", "message": {"content": "never mind, do this instead"}}], None),
    ([_said("tool_use", {"type": "tool_use", "id": "c4", "name": "AskUserQuestion"}),
      {"type": "user", "origin": {"kind": "task-notification"}, "message": {"content": "<task-notification/>"}}],
     "AskUserQuestion"),
    ([_said("tool_use", {"type": "tool_use", "id": "c5", "name": "Bash"})], "Bash"),
])
def test_pending_question_matrix(h: Harness, entries: list, expected: str | None) -> None:
    row = h.cli.add(tasks=0, kinds=[])
    state, path = h.transcript(row, "p")
    state["tempo"] = "blocked"
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))
    h.save(row, state)
    assert pending_question(state) == expected
    decision = h.manager.inspect()[0]
    if expected is None:
        assert decision["decision"] == "eligible_for_explicit_handoff"
    else:
        assert (decision["decision"], decision["reason"]) == ("defer", "awaiting_user_answer")


def test_pending_question_unknown_tail_and_wrong_transcript_wait(h: Harness) -> None:
    row = h.cli.add(tasks=0, kinds=[])
    state, path = h.transcript(row)
    # Only non-assistant rows inside the tail of a longer file: the transcript cannot say.
    filler = json.dumps({"type": "progress", "data": "x" * 1000}) + "\n"
    path.write_text(filler * (state_module.TRANSCRIPT_TAIL_BYTES // len(filler) + 5))
    assert pending_question(state) == state_module.UNKNOWN
    path.write_text(filler)
    assert pending_question(state) is None
    assert pending_question({**state, "linkScanPath": str(path.with_name("other.jsonl"))}) == state_module.UNKNOWN


def test_api_error_negative_control_detects_mutation(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """Treating an API-error stub as an open question must be caught by the matrix above."""
    row = h.cli.add(tasks=0, kinds=[])
    state, path = h.transcript(row, "m")
    state["tempo"] = "blocked"
    path.write_text(json.dumps({"type": "assistant", "isApiErrorMessage": True, "message": {
        "stop_reason": "stop_sequence", "model": "<synthetic>",
        "content": [{"type": "tool_use", "id": "x", "name": "Bash"}]}}) + "\n")
    assert pending_question(state) is None
    real_content = state_module._content

    def mutated(entry: dict) -> tuple:
        message, content = real_content(entry)
        return {k: v for k, v in message.items() if k != "model"}, content

    monkeypatch.setattr(state_module, "_content", mutated)
    patched = {k: v for k, v in state.items()}
    path.write_text(json.dumps({"type": "assistant", "message": {
        "model": "<synthetic>", "content": [{"type": "tool_use", "id": "x", "name": "Bash"}]}}) + "\n")
    assert pending_question(patched) == "Bash"


def test_blocked_turn_that_ended_on_a_question_is_transferable(h: Harness) -> None:
    def blocked_with(row: dict, tail: list | None) -> None:
        state, path = h.transcript(row, "p")
        if tail is not None:
            path.write_text("".join(json.dumps(e) + "\n" for e in tail))
        state["tempo"] = "blocked"
        h.save(row, state)

    ended = h.cli.add(tasks=0, kinds=[])
    blocked_with(ended, [{"type": "user", "message": {"content": "go"}},
                         _said("end_turn", {"type": "text", "text": "Done. What next?"}), {"type": "last-prompt"}])
    prompt = h.cli.add(tasks=0, kinds=[])
    blocked_with(prompt, [_said("tool_use", {"type": "tool_use", "id": "t1", "name": "AskUserQuestion", "input": {}})])
    missing = h.cli.add(tasks=0, kinds=[])
    blocked_with(missing, None)
    decisions = {r["job_id"]: (r["decision"], r["reason"]) for r in h.manager.inspect()}
    assert decisions[ended["id"]][0] == "eligible_for_explicit_handoff"
    assert decisions[prompt["id"]] == decisions[missing["id"]] == ("defer", "awaiting_user_answer")


# Monitor recovery and notices ----------------------------------------------------------

def test_live_monitor_is_rebuilt_after_one_labeled_notice(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    row, path = h.monitor()
    sent = []

    def deliver(config, target, text, message_id, **kwargs):
        sent.append((target["sessionId"], text, message_id, kwargs.get("expected_start")))
        notice = h.monitor_notice(path, message_id)
        h.monitor_receipt(path, "new-call", "new-watch", "observe-only", notice)

    monkeypatch.setattr(recovery, "deliver", deliver)
    result = h.manager.bump(row["id"])
    assert result["phase"] == "completed"
    assert result["monitor_recovery"]["phase"] == "rebuilt"
    assert not result["monitor_recovery"]["events_confirmed"]
    assert result["monitor_recovery"]["rebuilt"] == [{"old_task_id": "old-watch", "new_task_id": "new-watch"}]
    assert len(sent) == 1 and sent[0][0] == row["sessionId"]
    assert sent[0][3] == f"synthetic-start-{h.cli.rows[0]['pid']}"
    assert "不是用户的新任务" in sent[0][1] and "不得重跑" in sent[0][1]
    assert "DO_NOT_COPY_CREDENTIAL" not in json.dumps(result) and "observe-only" not in json.dumps(result)
    assert h.cli.calls == [["respawn", row["id"]]]


def test_uncertain_monitor_notification_is_never_resent_or_respawned(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    row, path = h.monitor()
    sent = []

    def uncertain(*args, **kwargs):
        sent.append(1)
        raise recovery.RecoveryError("inbox_delivery_unconfirmed")

    monkeypatch.setattr(recovery, "deliver", uncertain)
    for _ in range(2):
        with pytest.raises(SessionError, match="monitor_recovery_unconfirmed"):
            h.manager.bump(row["id"])
    assert sent == [1] and h.cli.calls == [["respawn", row["id"]]]
    transaction = read_object(h.manager.root / f"{row['id']}.json")
    assert transaction["monitor_recovery"]["phase"] == "sending"
    notice = h.monitor_notice(path, transaction["monitor_recovery"]["message_id"])
    h.monitor_receipt(path, "new-call", "new-watch", "observe-only", notice)
    assert h.manager.bump(row["id"])["phase"] == "completed"
    assert sent == [1] and h.cli.calls == [["respawn", row["id"]]]


def test_unknown_monitor_receipt_defers_before_any_respawn(h: Harness) -> None:
    row, path = h.monitor()
    path.write_text("")
    with pytest.raises(SessionError, match="monitor_receipt_not_found"):
        h.manager.bump(row["id"])
    assert h.cli.calls == []


def test_same_source_ambiguous_receipts_never_auto_match(h: Harness) -> None:
    row, path = h.monitor()
    info, _ = h.manager.transfer_inventory(row, OLD)
    manifest = {**info["monitor_recovery"], "message_id": str(uuid.uuid4())}
    notice = h.monitor_notice(path, manifest["message_id"])
    first = h.monitor_receipt(path, "new-call-1", "new-watch-1", "observe-only", notice)
    h.monitor_receipt(path, "new-call-2", "new-watch-2", "observe-only", (first, notice[1]))
    observed = recovery.recovery_status(manifest)
    assert not observed["confirmed"] and observed["rebuilt"] == []


def test_same_source_unrelated_turn_cannot_claim_migration(h: Harness) -> None:
    row, path = h.monitor()
    info, _ = h.manager.transfer_inventory(row, OLD)
    manifest = {**info["monitor_recovery"], "message_id": str(uuid.uuid4())}
    h.monitor_receipt(path, "before-call", "before-watch", "observe-only")
    assert not recovery.recovery_status(manifest)["confirmed"]
    notice = h.monitor_notice(path, manifest["message_id"])
    other = h.monitor_notice(path, str(uuid.uuid4()))
    h.monitor_receipt(path, "other-call", "other-watch", "observe-only", other)
    assert not recovery.recovery_status(manifest)["confirmed"]
    h.monitor_receipt(path, "recovery-call", "recovery-watch", "observe-only", notice)
    assert recovery.recovery_status(manifest)["rebuilt"] == [{"old_task_id": "old-watch", "new_task_id": "recovery-watch"}]


def test_wrong_source_or_request_blob_is_not_monitor_recovery(h: Harness) -> None:
    row, path = h.monitor()
    info, reason = h.manager.transfer_inventory(row, OLD)
    assert reason is None
    manifest = info["monitor_recovery"]
    h.monitor_receipt(path, "wrong-call", "wrong-watch", "different-source")
    assert not recovery.recovery_status(manifest)["confirmed"]
    with path.open("a") as out:
        out.write(json.dumps({"type": "api-request-blob", "message": {"content": [
            {"type": "tool_use", "id": "copied", "name": "Monitor", "input": {"command": "observe-only"}}]}}) + "\n")
    assert not recovery.recovery_status(manifest)["confirmed"]
    manifest = {**info["monitor_recovery"], "message_id": str(uuid.uuid4())}
    notice = h.monitor_notice(path, manifest["message_id"])
    h.monitor_receipt(path, "new-call", "new-watch", "observe-only", notice)
    assert recovery.recovery_status(manifest)["confirmed"]
    with path.open("a") as out:
        out.write(json.dumps({"type": "user", "origin": {"kind": "task-notification"}, "message": {
            "content": "<task-notification><task-id>new-watch</task-id><event>fixture</event></task-notification>"}}) + "\n")
    assert recovery.recovery_status(manifest)["events_confirmed"]


def test_forced_handoff_recovers_live_monitors_and_notifies(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    row, path = h.monitor()
    state = h.state(row)
    state["tempo"] = "active"
    h.save(row, state)
    sent = []

    def deliver(config, target, text, message_id, **kwargs):
        sent.append(text)
        h.monitor_receipt(path, "new-call", "new-watch", "observe-only", h.monitor_notice(path, message_id))

    monkeypatch.setattr(recovery, "deliver", deliver)
    with pytest.raises(SessionError, match="foreground_turn_or_prompt_active"):
        h.manager.bump(row["id"])
    result = h.manager.bump(row["id"], force=True)
    assert result["phase"] == "completed" and result["monitor_recovery"]["phase"] == "rebuilt"
    assert len(sent) == 1
    assert "不是用户的新任务" in sent[0] and "正在执行的这一轮回复已被中断" in sent[0]


def test_forced_notice_undeliverable_is_recorded_not_retried(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    row = h.busy(tasks=0, kinds=[])
    calls = []
    monkeypatch.setattr(recovery, "deliver", lambda *a, **k: calls.append(1) or (_ for _ in ()).throw(
        recovery.RecoveryError("inbox_socket_unavailable")))
    result = h.manager.bump(row["id"], force=True)
    assert result["phase"] == "completed" and result["forced"]
    assert result["interruption_notice"]["phase"] == "unconfirmed"
    assert result["interruption_notice"]["error"] == "inbox_socket_unavailable" and calls == [1]


# Attach verdicts and closing -----------------------------------------------------------

def test_attach_exit_verdict_is_the_worker_pid_not_the_exit_status(h: Harness) -> None:
    row = h.cli.add()
    old_pid, sid = row["pid"], row["sessionId"]
    h.manager.timeout, h.manager.settle = 3, 1.0
    assert h.manager.after_attach_exit(row["id"], sid, old_pid) == "detached"
    row["pid"] = None

    def claim() -> None:
        time.sleep(.3)
        row["pid"] = old_pid + 50

    threading.Thread(target=claim).start()
    assert h.manager.after_attach_exit(row["id"], sid, old_pid) == "reattach"
    row["state"], row["pid"] = "stopped", None
    assert h.manager.after_attach_exit(row["id"], sid, old_pid + 50) == "ended"
    # A pending respawn transaction forbids concluding from a transient state.
    row["state"] = "working"
    private_write(h.manager.root / f"{row['id']}.json", {"phase": "respawning", "session_id": sid,
                                                          "job_id": row["id"], "requested_at": time.time()})
    h.manager.timeout = .5
    h.cli.daemon_state = {"version": NEW, "pid": "61", "binary": h.bins[NEW]}
    assert h.manager.after_attach_exit(row["id"], sid, old_pid + 50, "60") == "reattach"
    h.cli.rows = []
    assert h.manager.after_attach_exit(row["id"], sid, old_pid) == "unverified"
    (h.manager.root / f"{row['id']}.json").unlink()
    h.manager.timeout = 3
    assert h.manager.after_attach_exit(row["id"], sid, old_pid) == "gone"


def test_daemon_switch_during_handoff_waits_for_the_new_worker(h: Harness) -> None:
    row = h.cli.add()
    old_pid, sid = row["pid"], row["sessionId"]
    h.manager.timeout, h.manager.settle = 5, 1.0
    private_write(h.manager.root / f"{row['id']}.json", {"phase": "respawning", "session_id": sid,
                                                          "job_id": row["id"], "requested_at": time.time()})
    h.cli.daemon_state = {"version": NEW, "pid": "61", "binary": h.bins[NEW]}
    h.cli.executables[61] = h.bins[NEW]
    row["state"], row["pid"] = "working", None
    seen = []

    def claim() -> None:
        time.sleep(.6)
        seen.append(time.monotonic())
        h.cli.executables[old_pid + 9] = h.bins[NEW]
        row["pid"] = old_pid + 9

    threading.Thread(target=claim).start()
    assert h.manager.after_attach_exit(row["id"], sid, old_pid, "50") == "reattach"
    assert seen and time.monotonic() >= seen[0], "returned before the new worker was claimed"
    # The client it reattaches with is the daemon's (new) binary.
    assert h.manager.attach_client(h.bins[OLD]) == h.bins[NEW]


def test_stale_failed_transaction_does_not_hold_the_pane(h: Harness) -> None:
    row = h.cli.add()
    private_write(h.manager.root / f"{row['id']}.json", {"phase": "respawning", "session_id": row["sessionId"],
                                                          "job_id": row["id"], "requested_at": time.time() - 3600})
    assert not h.manager.handoff_in_flight(row["id"])
    h.manager.timeout, h.manager.settle = 3, 1.0
    assert h.manager.after_attach_exit(row["id"], row["sessionId"], row["pid"]) == "detached"


def test_measured_respawn_transient_reattaches_instead_of_ending(h: Harness) -> None:
    row = h.cli.add()
    old_pid = row["pid"]
    h.manager.timeout, h.manager.settle = 5, 1.0
    row["state"], row["pid"] = "stopped", None

    def claim() -> None:
        time.sleep(.5)
        row["state"], row["pid"] = "blocked", old_pid + 7

    threading.Thread(target=claim).start()
    assert h.manager.after_attach_exit(row["id"], row["sessionId"], old_pid) == "reattach"


def test_attach_client_is_the_newest_known_binary(h: Harness) -> None:
    private_write(h.manager.root / "rollout.json", {"target_version": NEW, "target_binary": h.bins[NEW],
                                                    "requested_at": time.time()})
    # Daemon still OLD, rollout says NEW: never attach with the old one.
    assert h.manager.attach_client(h.bins[OLD]) == h.bins[NEW]
    (h.manager.root / "rollout.json").unlink()
    assert h.manager.attach_client(h.bins[OLD]) == h.bins[OLD]
    h.cli.daemon_state = None
    assert h.manager.attach_client(h.bins[OLD]) == h.bins[OLD]


def test_closing_an_idle_session_stops_it_a_working_one_is_left_running(h: Harness) -> None:
    idle = h.cli.add(tasks=0, kinds=[])
    assert h.manager.close(idle["id"], idle["sessionId"]) == ("stopped", {})
    assert h.cli.stops == [idle["id"]]
    shell = h.busy(kinds=["local_bash", "monitor"], tasks=2)
    state = h.state(shell)
    state["tempo"] = "idle"
    h.save(shell, state)
    outcome, detail = h.manager.close(shell["id"], shell["sessionId"])
    assert (outcome, detail["tasks"], detail["turn"]) == ("kept", 2, False)
    assert "2 个后台任务(后台命令、监控)" in close_message(outcome, detail, shell["id"])
    turn = h.busy(tasks=0, kinds=[])
    assert h.manager.close(turn["id"], turn["sessionId"])[0] == "kept"
    assert h.cli.stops == [idle["id"]]
    assert h.manager.close(idle["id"], idle["sessionId"])[0] == "gone"


def test_closing_judges_the_live_status_not_a_stale_job_file(h: Harness) -> None:
    stale = h.cli.add(tasks=0, kinds=[])
    state = h.state(stale)
    state["inFlight"]["queued"] = 1
    h.save(stale, state)
    assert h.manager.close(stale["id"], stale["sessionId"]) == ("stopped", {})
    shell = h.cli.add(tasks=1)
    assert h.manager.close(shell["id"], shell["sessionId"])[0] == "stopped"
    assert h.cli.stops == [stale["id"], shell["id"]]


def test_closing_rejudges_a_busy_status_that_is_just_settling(h: Harness) -> None:
    row = h.busy(tasks=0, kinds=[])
    h.manager.close_settle = 5
    seen = [0]
    real = h.cli.sessions

    def settling():
        seen[0] += 1
        if seen[0] == 3:
            row["status"] = "idle"
            state = h.state(row)
            state["tempo"] = "idle"
            h.save(row, state)
        return real()

    h.cli.sessions = settling
    assert h.manager.close(row["id"], row["sessionId"]) == ("stopped", {})
    assert seen[0] >= 3


def test_closing_keeps_a_scheduled_wakeup(h: Harness) -> None:
    row = h.cli.add(tasks=0, kinds=[])
    state = h.state(row)
    state["inFlight"]["wake"] = {"at": "later"}
    h.save(row, state)
    outcome, detail = h.manager.close(row["id"], row["sessionId"])
    assert (outcome, detail["wake"]) == ("kept", True)
    assert "约好了时间再跑一轮" in close_message(outcome, detail, row["id"])
    assert h.cli.stops == []


# Attach loop ---------------------------------------------------------------------------

class _Proc:
    """Attach client stand-in: exits with ``done`` once set; terminate/kill set it."""

    started: list = []

    def __init__(self, args, **kwargs) -> None:
        self.args, self.pid, self.done, self.polls = args, 4242, None, 0
        _Proc.started.append(args)

    def wait(self, timeout=None):
        self.polls += 1
        if self.polls > 20:
            raise AssertionError("the agent view was never noticed")
        if self.done is None:
            raise subprocess.TimeoutExpired("claude", timeout)
        return self.done

    def terminate(self) -> None:
        self.done = 143

    def kill(self) -> None:
        self.done = 137


def test_pane_closes_when_the_client_switches_to_the_agent_view(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    row = h.cli.add(version=NEW, tasks=0, kinds=[])
    h.manager.attach_client = lambda fallback: h.bins[NEW]
    h.host.titles[4242] = ["/x/versions/2.1.288/claude", "agents"]
    _Proc.started = []
    monkeypatch.setattr(attach_module.subprocess, "Popen", _Proc)
    monkeypatch.setattr(attach_module, "lease", lambda path: None)
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        assert attach_module.attach_loop(h.manager, h.cli, row["id"], row["sessionId"]) == 0
    assert h.cli.stops == [row["id"]]
    assert "已停止这个会话" in err.getvalue()
    for title, left in ((["/x/claude", "attach", "ab12cd34"], False), ([], False), (["/x/claude", "agents"], True)):
        h.host.titles[1] = title
        assert attach_module.client_left_session(h.manager, 1) is left


def test_pane_loop_queries_follow_its_attach_client(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    h.cli.binary = h.bins[OLD]
    row = h.cli.add()
    h.manager.attach_client = lambda fallback: h.bins[NEW]
    leased = []
    seen = []

    class Proc:
        def __init__(self, args, **kwargs):
            self.args, self.pid = args, 1
            seen.append((args, h.manager.cli.binary))

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(attach_module, "lease", lambda path: leased.append(path))
    monkeypatch.setattr(attach_module.subprocess, "Popen", Proc)
    h.manager.after_attach_exit = lambda *a: "detached"
    attach_module.attach_loop(h.manager, h.cli, row["id"], row["sessionId"])
    assert seen == [([h.bins[NEW], "attach", row["id"]], h.bins[NEW])]
    assert leased == [h.bins[OLD], h.bins[NEW]]


def test_tight_reattach_loop_is_a_fault(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    row = h.cli.add(version=NEW)
    h.manager.attach_client = lambda fallback: fallback

    class Proc:
        def __init__(self, args, **kwargs):
            self.pid = 1

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(attach_module.subprocess, "Popen", Proc)
    monkeypatch.setattr(attach_module, "lease", lambda path: None)
    h.manager.after_attach_exit = lambda *a: "reattach"
    with pytest.raises(SessionError, match="attach_replacement_loop"):
        attach_module.attach_loop(h.manager, h.cli, row["id"], row["sessionId"])


def test_open_panes_pick_up_fixes_but_never_a_broken_edit(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    good = h.root / "good-entry"
    good.write_text("#!/bin/sh\nexit 0\n")
    good.chmod(0o700)
    broken = h.root / "broken-entry"
    broken.write_text("#!/bin/sh\nexit 1\n")
    broken.chmod(0o700)
    loaded = attach_module.code_identity([str(good)])
    monkeypatch.setattr(attach_module, "LOADED_AT", 0)
    assert attach_module.source_changed([str(good)], loaded)
    assert not attach_module.source_changed([str(broken)], loaded)        # negative control: it must start
    monkeypatch.setattr(attach_module, "LOADED_AT", time.time() + 3600)
    assert not attach_module.source_changed([str(good)], loaded)
    # A replaced install (another entry path) counts as changed when it starts.
    assert attach_module.source_changed([str(good)], (str(h.root / "old-entry"), 0.0))
    # The pane re-executes into `attach` with the same job and session id.
    calls = []
    monkeypatch.setattr(attach_module, "LOADED_AT", 0)

    def execv(path, argv):
        calls.append((path, argv))
        raise SystemExit(0)

    monkeypatch.setattr(attach_module.os, "execv", execv)
    sid = str(uuid.UUID(int=1))
    with pytest.raises(SystemExit):
        attach_module.attach_loop(h.manager, h.cli, "abcdef12", sid, [str(good), "--state-dir", "/s"])
    assert calls == [(str(good), [str(good), "--state-dir", "/s", "attach", "--job", "abcdef12", "--session-id", sid])]
