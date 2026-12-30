"""Session supervisor: rollout, re-anchoring, the drainer, status, unattested writers and pinned binaries."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

import mpclaude.handoff_recovery as recovery
import mpclaude.session_supervisor_controller as controller_module
import mpclaude.session_supervisor_drain as drain_module
from mpclaude.session_supervisor_state import (
    FORCEABLE, INVENTORY_FIELDS, SessionError, attested_versions, private_write, read_object, write_attestation,
)
from mpclaude.session_supervisor_status import render_status
from mpclaude.session_supervisor_strings import DRAIN_START
from mpclaude.supervisor import lease, pin_release, prune_releases, ReleaseError
from mpcore import fs
from mpcore.process import ProcessResult

from test_session_supervisor_fakes import NEW, OLD, UNATTESTED, UNKNOWN, Harness, Ticking, h  # noqa: F401


# Rollout -------------------------------------------------------------------------------

def test_rollout_moves_every_idle_session_waits_for_busy_and_lists_interactive(h: Harness) -> None:
    idle = h.cli.add()
    busy = h.busy()
    h.cli.add(kind="interactive")
    current = h.cli.add(version=NEW)
    unknown = h.cli.add(version=UNATTESTED)

    def finish_turn() -> None:
        time.sleep(1.2)
        busy["status"] = "idle"
        state = h.state(busy)
        state["tempo"] = "idle"
        h.save(busy, state)

    threading.Thread(target=finish_turn).start()
    outcome = h.manager.rollout(wait=6)
    assert outcome[idle["id"]]["result"] == outcome[busy["id"]]["result"] == "replaced"
    assert outcome[unknown["id"]] == {"result": "deferred", "job_id": unknown["id"],
                                      "reason": "task_inventory_version_unattested", "kind": "background"}
    assert current["id"] not in outcome
    interactive = [v for v in outcome.values() if v.get("kind") == "interactive"]
    assert len(interactive) == 1 and interactive[0]["reason"] == "interactive_requires_official_bg"
    assert [c for c in h.cli.calls if c[0] == "respawn"] == [["respawn", idle["id"]], ["respawn", busy["id"]]]
    assert h.cli.mutations == 2


def test_rollout_wait_is_bounded_and_busy_session_is_left_running(h: Harness) -> None:
    busy = h.busy()
    started = time.monotonic()
    outcome = h.manager.rollout(wait=1.5, force=False)
    assert time.monotonic() - started < 5
    assert outcome[busy["id"]]["result"] == "deferred"
    assert outcome[busy["id"]]["reason"] == "foreground_turn_or_prompt_active"
    assert h.cli.calls == [] and h.cli.rows[0]["pid"] == busy["pid"]


def test_rollout_forces_busy_and_notifies_session_when_wait_expires(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    # A rollout never leaves a session behind on an older binary: after the wait it
    # force-respawns with an inbox notice naming what was interrupted.
    busy = h.busy(tasks=2, kinds=["local_bash", "local_agent"])
    state = h.state(busy)
    state["fan"] = [{"id": "shell-0", "kind": "shell"}, {"id": "agent-1", "kind": "agent"}]
    h.save(busy, state)
    delivered = []
    monkeypatch.setattr(recovery, "deliver", lambda config, target, text, msgid, **kw:
                        delivered.append((target["sessionId"], text, msgid)))
    outcome = h.manager.rollout(wait=0.05)
    assert outcome[busy["id"]]["result"] == "replaced" and outcome[busy["id"]]["forced"]
    assert h.cli.calls == [["respawn", busy["id"]]]
    assert len(delivered) == 1
    text = delivered[0][1]
    for needle in ("本会话在更新等待窗口结束时仍有未完成项", "正在执行的这一轮回复已被中断", "后台命令", "子 agent",
                   "shell-0", "agent-1"):
        assert needle in text
    transaction = read_object(h.manager.root / f"{busy['id']}.json")
    assert transaction["forced"] and transaction["phase"] == "completed"
    assert transaction["interrupted"]["kinds"] == ["local_agent", "local_bash"]
    assert transaction["interruption_notice"]["phase"] == "sent"


def test_force_at_deadline_negative_control(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the forced respawn at the deadline the busy session would be left behind."""
    busy = h.cli.add(status="busy", tasks=1, kinds=["local_agent"])
    monkeypatch.setattr(recovery, "deliver", lambda *a, **k: None)
    assert h.manager.rollout(wait=0)[busy["id"]]["result"] == "replaced"
    mutated = h.controller()
    mutated.attach_clients, mutated.anchor_route = (lambda: []), (lambda: "direct")
    real_bump = mutated.bump

    def bump_without_force(short, reanchor_to=None, *, force=False):
        if force:
            raise SessionError("nontransferable_or_unverified_tasks")
        return real_bump(short, reanchor_to)

    mutated.bump = bump_without_force
    again = h.cli.add(status="busy", tasks=1, kinds=["local_agent"])
    assert mutated.rollout(wait=0)[again["id"]]["result"] != "replaced"
    assert "nontransferable_or_unverified_tasks" in FORCEABLE


def test_rollout_waits_for_old_attach_clients_then_hands_off(h: Harness) -> None:
    row = h.cli.add()
    seen = []

    def clients():
        seen.append(read_object(h.manager.root / "rollout.json"))
        return [(4242, OLD)] if len(seen) < 3 else []

    h.manager.attach_clients = clients
    h.manager.attach_wait = 10
    outcome = h.manager.rollout(wait=1)
    assert outcome[row["id"]]["result"] == "replaced" and "attach_clients" not in outcome
    assert len(seen) >= 3
    # Panes learn the target from the marker; it is gone once the rollout ends.
    assert (seen[0]["target_version"], seen[0]["target_binary"]) == (NEW, h.bins[NEW])
    assert not (h.manager.root / "rollout.json").exists()


def test_rollout_reports_attach_clients_that_never_upgrade(h: Harness) -> None:
    row = h.cli.add()
    h.clients[:] = [(4242, OLD), (4343, NEW), (4444, None)]
    h.manager.attach_wait = .3
    outcome = h.manager.rollout(wait=0)
    assert outcome["attach_clients"] == {"result": "old_attach_clients", "pids": [4242, 4444]}
    assert outcome[row["id"]]["result"] == "replaced"


def test_worker_that_comes_back_on_the_old_binary_is_retried(h: Harness) -> None:
    row = h.cli.add()
    h.cli.race_old_once = True
    outcome = h.manager.rollout(wait=5)
    assert outcome[row["id"]]["result"] == "replaced"
    assert h.cli.mutations == 2
    assert h.cli.executables[h.cli.rows[0]["pid"]] == h.bins[NEW]
    # One transaction file, closed as completed; never resumed as respawning.
    assert read_object(h.manager.root / f"{row['id']}.json")["phase"] == "completed"


def test_rollout_reports_pruned_binaries(h: Harness) -> None:
    h.cli.add()
    h.manager.prune_pinned = lambda: ["2.1.286-gone"]
    assert h.manager.rollout(wait=0)["pinned_binaries"] == {"result": "pruned", "versions": ["2.1.286-gone"]}


def test_rollout_and_reanchor_defer_caller_session_even_with_force(h: Harness) -> None:
    """D-08: rollout(wait=0, force=True) and reanchor never bump the caller's own live Claude session."""
    self_session = h.busy()
    other_session = h.cli.add()
    h.host.ancestor_pids = lambda pid=None: {os.getpid(), self_session["pid"]}  # type: ignore[attr-defined]

    outcome = h.manager.rollout(wait=0, force=True)
    assert outcome[self_session["id"]] == {
        "result": "deferred",
        "job_id": self_session["id"],
        "reason": "deferred: would kill caller",
        "kind": "background",
    }
    assert outcome[other_session["id"]]["result"] == "replaced"
    assert [c for c in h.cli.calls if c[0] == "respawn"] == [["respawn", other_session["id"]]]

    # Same protection during reanchor.
    _anchored(h)
    self_new = h.cli.add(version=NEW)
    other_new = h.cli.add(version=NEW)
    h.host.ancestor_pids = lambda pid=None: {os.getpid(), self_new["pid"]}  # type: ignore[attr-defined]
    reanchor_out = h.manager.reanchor(wait=0)
    assert reanchor_out[self_new["id"]] == {
        "result": "deferred",
        "job_id": self_new["id"],
        "reason": "deferred: would kill caller",
    }
    assert reanchor_out[other_new["id"]]["result"] == "reanchored"


# Re-anchoring --------------------------------------------------------------------------

def _anchored(h: Harness) -> None:
    # tmux tree now under anchor 500; everything older is charged to the old one, 999.
    write_attestation(h.base, NEW, {"inFlight": "dict"}, dict(INVENTORY_FIELDS))
    h.manager.known = attested_versions(h.base)
    h.cli.daemon_state = {"version": NEW, "pid": "60", "binary": h.bins[NEW]}
    h.cli.executables[60] = h.bins[NEW]
    h.cli.spawn_anchor = 500
    h.host.tree, h.host.anchors = 500, {500, 999}


def test_reanchor_moves_workers_and_the_supervisor_into_the_tree(h: Harness) -> None:
    _anchored(h)
    a, b = h.cli.add(version=NEW), h.cli.add(version=NEW)
    outcome = h.manager.reanchor(wait=2)
    assert {k: v["result"] for k, v in outcome.items()} == {a["id"]: "reanchored", b["id"]: "reanchored"}
    # The daemon charged elsewhere is stopped (workers kept); the respawns start one in-tree.
    assert h.cli.daemon_stops == 1 and h.cli.calls[0] == ["daemon", "stop", "--any", "--keep-workers"]
    for row in h.cli.rows:
        assert h.cli.charged[row["pid"]] == 500
    assert h.cli.mutations == 2


def test_reanchor_waits_for_a_busy_session_and_calls_it_deferred(h: Harness) -> None:
    _anchored(h)
    busy = h.busy(version=NEW)
    idle = h.cli.add(version=NEW)
    clock = Ticking().install(h.manager)
    outcome = h.manager.reanchor(wait=30)
    assert outcome[idle["id"]]["result"] == "reanchored"
    assert outcome[busy["id"]] == {"result": "deferred", "job_id": busy["id"],
                                   "reason": "foreground_turn_or_prompt_active"}
    assert clock.now >= 30 and h.cli.mutations == 1


def test_reanchor_leaves_workers_already_in_the_tree_alone(h: Harness) -> None:
    _anchored(h)
    a = h.cli.add(version=NEW)
    h.cli.charged[a["pid"]] = h.cli.charged[60] = 500
    assert h.manager.reanchor(wait=0) == {}
    assert h.cli.calls == [] and h.cli.mutations == 0


def test_reanchor_without_an_anchored_tmux_tree_does_nothing(h: Harness) -> None:
    h.host.anchors, h.host.tree = {500}, None
    h.cli.add()
    with pytest.raises(SessionError, match="tmux_tree_not_anchored"):
        h.manager.reanchor(wait=0)
    assert h.cli.calls == []
    h.host.anchors = set()
    assert h.manager.reanchor(wait=0) == {}


def test_reanchor_reports_processes_still_charged_elsewhere(h: Harness) -> None:
    _anchored(h)
    h.cli.charged[60] = 500
    h.host.escaped[999] = [(1, "zsh"), (2, "claude")]
    assert h.manager.reanchor(wait=0) == {"_stragglers": {"result": "still_charged_elsewhere", "count": 2}}


def test_reanchor_uses_the_running_supervisors_binary_when_it_is_newer(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    pinned = []

    def fake_pin(cli, root):
        pinned.append(cli.binary)
        return types.SimpleNamespace(binary=cli.binary, version=lambda: "2.1.300"), None

    monkeypatch.setattr(controller_module, "pin_cli", fake_pin)
    h.cli.executables[70] = h.bins[UNKNOWN]
    newer = h.manager.newer_supervisor_binary({"version": "2.1.300", "pid": "70"})
    assert (newer.binary, pinned) == (h.bins[UNKNOWN], [h.bins[UNKNOWN]])
    h.cli.binary = h.bins[NEW]
    # Not newer, or unknown: keep our own (never a downgrade either way).
    assert h.manager.newer_supervisor_binary({"version": NEW, "pid": "70"}) is None
    assert h.manager.newer_supervisor_binary({"version": OLD, "pid": "70"}) is None
    assert h.manager.newer_supervisor_binary(None) is None


# Drainer -------------------------------------------------------------------------------

def test_drain_moves_a_left_behind_session_the_moment_it_goes_idle(h: Harness) -> None:
    row = h.busy()
    passes, markers = [], []
    real = h.manager.drain_pass
    h.manager.drain_pass = lambda *a: passes.append(1) or real(*a)

    def on_sleep(n: int) -> None:
        markers.append(read_object(h.manager.root / "rollout.json"))
        if n == 5:
            row["status"] = "idle"
            state = h.state(row)
            state["tempo"] = "idle"
            h.save(row, state)

    Ticking(on_sleep).install(h.manager)
    assert h.manager.drain(until=600) == {"result": "done", "pending": {}, "failed": {}}
    assert h.cli.calls == [["respawn", row["id"]]]
    assert h.cli.executables[h.cli.rows[0]["pid"]] == h.bins[NEW]
    # One full look at the start, the next one only because its state changed.
    assert len(passes) == 2
    assert (markers[0]["target_version"], markers[0]["pid"], markers[0]["by"]) == (NEW, os.getpid(), "drain")
    assert not (h.manager.root / "rollout.json").exists()
    assert read_object(h.manager.root / "drain.json")["result"] == "done"


def test_drain_gives_way_to_the_next_update(h: Harness) -> None:
    row = h.busy()
    a, b = h.root / "a", h.root / "b"
    a.write_text("a")
    b.write_text("b")
    link = h.root / "claude-link"
    link.symlink_to(a)

    def on_sleep(n: int) -> None:
        if n == 3:
            link.unlink()
            link.symlink_to(b)

    Ticking(on_sleep).install(h.manager)
    outcome = h.manager.drain(until=600, source=str(link))
    assert outcome["result"] == "superseded" and h.cli.mutations == 0
    assert outcome["pending"] == {row["id"]: "foreground_turn_or_prompt_active"}


def test_drain_stops_at_its_deadline_and_says_what_is_left(h: Harness) -> None:
    row = h.busy()
    Ticking().install(h.manager)
    outcome = h.manager.drain(until=30)
    assert outcome["result"] == "deadline"
    assert outcome["pending"] == {row["id"]: "foreground_turn_or_prompt_active"}
    assert read_object(h.manager.root / "drain.json")["pending"] == outcome["pending"]


def test_drain_never_repeats_a_respawn_whose_outcome_is_unknown(h: Harness) -> None:
    row = h.cli.add()
    calls = []

    def bump(short, reanchor_to=None):
        calls.append(short)
        raise SessionError("handoff_unverified_do_not_replay")

    h.manager.bump = bump
    Ticking().install(h.manager)
    assert h.manager.drain(until=600) == {"result": "failed", "pending": {},
                                          "failed": {row["id"]: "handoff_unverified_do_not_replay"}}
    assert calls == [row["id"]]


def test_drain_gives_up_after_bounded_retries(h: Harness) -> None:
    row = h.cli.add()
    h.manager.bump = lambda short, reanchor_to=None: (_ for _ in ()).throw(SessionError("worker_came_back_on_old_binary"))
    h.manager.drain_poll = 1
    Ticking().install(h.manager)
    outcome = h.manager.drain(until=600)
    assert outcome["failed"] == {row["id"]: "gave_up_after_retries:worker_came_back_on_old_binary"}


def test_drain_leaves_current_newer_and_workerless_sessions_alone(h: Harness) -> None:
    h.cli.add(version=NEW)
    h.cli.add(version=UNKNOWN)
    h.cli.add()["pid"] = None
    Ticking().install(h.manager)
    assert h.manager.drain(until=600) == {"result": "done", "pending": {}, "failed": {}}
    assert h.cli.mutations == 0


def test_drain_also_moves_workers_charged_to_another_anchor(h: Harness) -> None:
    _anchored(h)
    h.cli.add(version=NEW)
    Ticking().install(h.manager)
    assert h.manager.drain(until=600)["result"] == "done"
    assert h.cli.charged[h.cli.rows[0]["pid"]] == 500 and h.cli.mutations == 1


def test_one_drainer_at_a_time(h: Harness) -> None:
    h.manager.drain_lock_wait = .05
    h.cli.add()
    with (h.manager.root / "drain.lock").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert h.manager.drain(until=600)["result"] == "already_running"
    assert h.cli.observations == 0


def test_late_monitor_receipt_closes_failed_drainer_without_resend(h: Harness) -> None:
    row, path = h.monitor()
    manifest = {**recovery.snapshot(h.config, h.state(row), 1), "message_id": "00000000-0000-4000-8000-000000000001"}
    private_write(h.manager.root / f"{row['id']}.json", {"phase": "recovery_unconfirmed", "job_id": row["id"],
                                                          "session_id": row["sessionId"], "monitor_recovery": manifest,
                                                          "transaction_id": "t"})
    failed = {row["id"]: "monitor_recovery_unconfirmed"}
    h.monitor_receipt(path, "late-call", "late-watch", "observe-only", h.monitor_notice(path, manifest["message_id"]))
    assert h.manager.drain_pass(h.cli, NEW, failed, {}, {}) == {}
    assert failed == {} and h.cli.calls == []
    assert read_object(h.manager.root / f"{row['id']}.json")["phase"] == "completed"


def test_drain_starts_detached_inside_the_anchored_tree(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    h.route = "tmux"
    h.host.anchor_labels, h.host.tmux_socket = ("org.example.tmux",), "mp-test-sock"
    h.host.shell_result = ProcessResult(argv=["tmux"], returncode=0, stdout=b"", stderr=b"", timed_out=False,
                                        duration_ms=0)
    monkeypatch.setattr(drain_module, "entry_argv", lambda env=None: ["/opt/example/bin/claude-session-supervisor"])
    assert h.manager.start_drain("/opt/example/bin/claude", 600) == "tmux"
    run = h.host.shell_runs[0]
    # The shell backgrounds it and returns; all output goes to the private log.
    assert run["suffix"].endswith(" 2>&1 </dev/null & exit 0") and str(h.manager.root / "drain.log") in run["suffix"]
    assert run["argv"][:2] == ["env", "CLAUDE_CONFIG_DIR=" + str(h.config)]
    assert run["argv"][2:] == ["/opt/example/bin/claude-session-supervisor", "--binary", "/opt/example/bin/claude",
                               "--state-dir", str(h.base), "--tmux-socket", "mp-test-sock",
                               "--anchor-labels", "org.example.tmux", "drain", "--until", "600"]
    h.route = "direct"
    spawned = []

    class Popen:
        def __init__(self, argv, **kwargs):
            spawned.append(kwargs)

    monkeypatch.setattr(drain_module.subprocess, "Popen", Popen)
    assert h.manager.start_drain("/opt/example/bin/claude", 600) == "direct"
    assert spawned[0]["start_new_session"] and spawned[0]["stdin"] is subprocess.DEVNULL
    assert (h.manager.root / "drain.log").stat().st_mode & 0o777 == 0o600
    h.route = "tmux"
    h.host.shell_result = ProcessResult(argv=["tmux"], returncode=1, stdout=b"", stderr=b"", timed_out=False,
                                        duration_ms=0)
    with pytest.raises(SessionError, match="drain_start_failed"):
        h.manager.start_drain("/opt/example/bin/claude", 600)


# Status and unattested writers ---------------------------------------------------------

def test_status_says_how_many_run_where_and_what_is_left(h: Harness) -> None:
    _anchored(h)
    h.host.names = {500: "Example Host", 999: "Old Host"}
    moved = h.cli.add(version=NEW)
    h.cli.charged[moved["pid"]] = 500
    left = h.busy(version=NEW)
    empty = h.cli.add()
    empty["pid"] = None
    interactive = h.cli.add(kind="interactive", version=OLD)
    private_write(h.manager.root / "drain.json", {"pid": os.getpid(), "pending": {left["id"]: "foreground_turn_or_prompt_active"}})
    h.host.windows = {moved["sessionId"]: ["1"], left["sessionId"]: ["2"]}
    h.host.escaped = {999: [(1, "claude"), (2, "zsh")]}
    h.host.titles = {moved["pid"]: ["claude", "bg-spare"], 60: ["claude", "daemon"], 300: ["claude", "attach", "x"]}
    h.cli.executables[300] = h.bins[NEW]
    st = h.manager.status()
    by = {x["id"]: x for x in st["sessions"]}
    assert len(st["sessions"]) == 3 and [e["id"] for e in st["empty"]] == [empty["id"]]
    assert by[moved["id"]]["anchor"]["current"] and not by[left["id"]]["anchor"]["current"]
    assert by[interactive["id"]]["behind"]
    assert st["processes"] == {"worker": 1, "supervisor": 1, "attach": 1}
    # Fixture rows have no cwd: the session is named by its job id.
    assert st["retired"] == [{"pid": 999, "name": "Old Host", "processes": 2, "sessions": [left["id"], interactive["id"]]}]
    text = "\n".join(render_status(st))
    for needle in ("3 个在跑", "1 个空会话", "还在旧锚点 Old Host", "正在干活,这一轮结束就搬", "自动搬运在运行", "交互式",
                   "后台总管 1 · 会话进程 1 · 窗口连接 1(共 3 个 claude 进程)"):
        assert needle in text, needle


def test_status_without_anchors_never_claims_an_old_anchor(h: Harness) -> None:
    h.cli.add(version=NEW)
    st = h.manager.status()
    assert st["sessions"][0]["anchor"] == {"pid": None, "name": None, "current": True}
    assert "旧锚点" not in "\n".join(render_status(st))


def test_status_keeps_failed_migration_visible(h: Harness) -> None:
    row = h.cli.add(version=NEW)
    private_write(h.manager.root / "drain.json", {"result": "failed", "pending": {},
                                                  "failed": {row["id"]: "monitor_recovery_unconfirmed"}})
    st = h.manager.status()
    assert st["drain"]["failed"] == {row["id"]: "monitor_recovery_unconfirmed"}
    text = "\n".join(render_status(st))
    assert "交接未完成" in text and "尚未确认重建" in text


def test_status_reconciles_late_receipt_after_drainer_stopped(h: Harness) -> None:
    row, path = h.monitor()
    manifest = {**recovery.snapshot(h.config, h.state(row), 1), "message_id": "00000000-0000-4000-8000-000000000002"}
    private_write(h.manager.root / f"{row['id']}.json", {"phase": "recovery_unconfirmed", "job_id": row["id"],
                                                          "session_id": row["sessionId"], "monitor_recovery": manifest,
                                                          "transaction_id": "t"})
    private_write(h.manager.root / "drain.json", {"result": "failed", "failed": {row["id"]: "monitor_recovery_unconfirmed"}})
    h.monitor_receipt(path, "late-call", "late-watch", "observe-only", h.monitor_notice(path, manifest["message_id"]))
    st = h.manager.status()
    assert st["drain"]["failed"] == {} and st["recoveries"][row["id"]]["confirmed"]
    assert "交接未完成" not in "\n".join(render_status(st))
    assert h.cli.calls == []
    # Read-only: the historical drain record is left as it was.
    assert read_object(h.manager.root / "drain.json")["result"] == "failed"


def test_stopped_drainer_names_the_command_that_starts_it(h: Harness) -> None:
    row = h.cli.add(version=NEW)
    private_write(h.manager.root / "drain.json", {"result": "deadline", "failed": {},
                                                  "pending": {row["id"]: "nontransferable_or_unverified_tasks"}})
    text = "\n".join(render_status(h.manager.status()))
    assert DRAIN_START.endswith(" drain --start")
    assert f"自动搬运没在跑({DRAIN_START} 会重新启动它)" in text
    assert "强制交接" in text


def test_unattested_lists_running_writers_not_only_the_installed_one(h: Harness) -> None:
    h.cli.daemon_state = {"version": NEW, "pid": "60", "binary": h.bins[NEW]}
    h.cli.executables[60] = h.bins[NEW]
    h.cli.add(version=OLD)
    h.cli.add(version=UNKNOWN)
    assert h.manager.unattested() == [(NEW, h.bins[NEW]), (UNKNOWN, h.bins[UNKNOWN])]
    write_attestation(h.base, NEW, {}, dict(INVENTORY_FIELDS))
    write_attestation(h.base, UNKNOWN, {}, dict(INVENTORY_FIELDS))
    h.manager.known = attested_versions(h.base)
    assert h.manager.unattested() == []


# Pinned binaries -----------------------------------------------------------------------

def _pin(versions: Path, name: str) -> str:
    directory = versions / name
    directory.mkdir(parents=True)
    (directory / "claude").write_text("x")
    return str((directory / "claude").resolve())


def test_prune_keeps_current_and_in_use_pinned_binaries_only(h: Harness) -> None:
    versions = h.base / "versions"
    current, in_use, unused = _pin(versions, "2.1.288-cur"), _pin(versions, "2.1.287-old"), _pin(versions, "2.1.286-gone")
    h.cli.binary = current
    h.manager.executables_in_use = lambda: {in_use, "/bin/zsh"}
    assert h.manager.prune_pinned() == ["2.1.286-gone"]
    assert Path(current).exists() and Path(in_use).exists() and not Path(unused).parent.exists()


def test_prune_skips_a_copy_a_pane_loop_leases(h: Harness) -> None:
    versions = h.base / "versions"
    h.cli.binary = _pin(versions, "2.1.288-cur")
    leased, unused = _pin(versions, "2.1.287-pane"), _pin(versions, "2.1.286-gone")
    h.manager.executables_in_use = lambda: set()
    held = lease(leased)
    try:
        assert h.manager.prune_pinned() == ["2.1.286-gone"]
        assert Path(leased).exists()
    finally:
        held.close()
    assert h.manager.prune_pinned() == ["2.1.287-pane"]
    assert lease(unused) is None


def test_prune_removes_an_interrupted_copy_and_never_follows_symlinks(tmp_path: Path) -> None:
    versions = tmp_path / "versions"
    (versions / "2.1.1-partial").mkdir(parents=True)
    target = tmp_path / "outside"
    target.write_text("x")
    (versions / "2.1.2-link").mkdir()
    (versions / "2.1.2-link" / "claude").symlink_to(target)
    assert prune_releases(versions, set()) == ["2.1.1-partial"]
    assert target.exists() and (versions / "2.1.2-link").exists()


def test_pin_release_copies_once_and_refuses_changed_bytes(tmp_path: Path) -> None:
    source = tmp_path / "installed" / "claude"
    source.parent.mkdir()
    source.write_bytes(b"release one")
    asked = []

    def version_of(path: Path) -> str:
        asked.append(Path(path).name)
        return "2.1.9"

    first = pin_release(source, tmp_path / "root", version_of=version_of)
    assert first.binary.read_bytes() == b"release one" and first.binary.stat().st_mode & 0o777 == 0o700
    assert first.binary.stat().st_ino != source.stat().st_ino
    assert first.binary.parent.name == "2.1.9-" + first.digest[:16]
    again = pin_release(source, tmp_path / "root", version_of=version_of)
    assert again == first and len(asked) == 4
    first.binary.chmod(0o600)
    first.binary.write_bytes(b"tampered")
    with pytest.raises(ReleaseError, match="pinned_binary_changed"):
        pin_release(source, tmp_path / "root", version_of=version_of)
    with pytest.raises(ReleaseError, match="pinned_version_mismatch"):
        pin_release(source, tmp_path / "other", version_of=lambda p: "2.1.9" if Path(p) == source else "2.1.8")
    with pytest.raises(ReleaseError, match="version_unrecognized"):
        pin_release(source, tmp_path / "third", version_of=lambda p: "../escape")


def test_pin_release_survives_source_unlink_and_falls_back_when_clone_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "installed" / "claude"
    source.parent.mkdir()
    source.write_bytes(b"release cow payload")
    cloned = pin_release(source, tmp_path / "cow", version_of=lambda _: "2.1.10")
    assert cloned.binary.stat().st_ino != source.stat().st_ino

    monkeypatch.setattr(fs, "_try_clone_fd", lambda _fd, _dir_fd, _name: False)
    copied = pin_release(source, tmp_path / "fallback", version_of=lambda _: "2.1.10")
    source.unlink()
    assert cloned.binary.read_bytes() == b"release cow payload"
    assert copied.binary.read_bytes() == b"release cow payload"
    assert copied.binary.stat().st_mode & 0o777 == 0o700


@pytest.mark.skipif(sys.platform != "darwin", reason="requires APFS clone tracking and Darwin quarantine")
def test_pin_release_clones_real_apfs_bytes_without_quarantine(tmp_path: Path) -> None:
    source = tmp_path / "installed"
    source.write_bytes(b"release payload\n" * 4096)
    source.chmod(0o755)
    source_id = fs.apfs_clone_id(source)
    if source_id is None:
        pytest.skip("temporary filesystem does not expose APFS clone IDs")
    quarantine = "com.apple.quarantine"
    subprocess.run(["/usr/bin/xattr", "-w", quarantine, "0081;00000001;Test;", str(source)], check=True)
    pinned = pin_release(source, tmp_path / "pins", version_of=lambda _: "2.1.11")
    assert fs.apfs_clone_id(pinned.binary) == source_id
    assert pinned.binary.stat().st_ino != source.stat().st_ino
    assert pinned.binary.stat().st_mode & 0o777 == 0o700 and source.stat().st_mode & 0o777 == 0o755
    assert quarantine in subprocess.check_output(["/usr/bin/xattr", str(source)], text=True).splitlines()
    assert quarantine not in subprocess.check_output(["/usr/bin/xattr", str(pinned.binary)], text=True).splitlines()


def test_pin_release_accepts_a_state_root_reached_through_a_directory_alias(tmp_path: Path) -> None:
    source = tmp_path / "installed"
    source.write_bytes(b"release payload")
    real = tmp_path / "state"
    real.mkdir()
    alias = tmp_path / "state-alias"
    alias.symlink_to(real, target_is_directory=True)
    pinned = pin_release(source, alias / "pins", version_of=lambda _: "2.1.12")
    assert pinned.binary.is_relative_to(alias) and pinned.binary.read_bytes() == b"release payload"
    assert pinned.binary.resolve().is_relative_to(real)


def test_pin_release_rejects_a_source_that_changed_after_hashing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mpclaude import supervisor as sup

    source = tmp_path / "installed"
    source.write_bytes(b"release payload")
    original = fs.clone_file_atomic

    def mutate_before_clone(*args, **kwargs):
        source.write_bytes(b"changed bytes")
        return original(*args, **kwargs)

    monkeypatch.setattr(sup, "clone_file_atomic", mutate_before_clone)
    with pytest.raises(ReleaseError, match="pinned_binary_changed"):
        pin_release(source, tmp_path / "pins", version_of=lambda _: "2.1.12")
    assert list((tmp_path / "pins").rglob("claude")) == []
    assert list((tmp_path / "pins").rglob("*.tmp")) == []


def test_pin_binary_end_to_end_with_an_executable_release(tmp_path: Path) -> None:
    from mpclaude.session_supervisor_claude import pin_binary
    source = tmp_path / "bin" / "claude"
    source.parent.mkdir()
    source.write_text("#!/bin/sh\necho '2.1.77 (Claude Code)'\n")
    source.chmod(0o700)
    pinned = pin_binary(source, tmp_path / "state")
    assert pinned.version == "2.1.77" and pinned.binary.exists()
    held = lease(pinned.binary)
    try:
        with pytest.raises(BlockingIOError):
            from mpclaude.supervisor import delete_release
            delete_release(pinned.binary)
    finally:
        held.close()
    assert prune_releases(tmp_path / "state" / "versions", set()) == [pinned.binary.parent.name]


def test_old_attach_client_from_a_pinned_path_with_spaces_is_seen(h: Harness) -> None:
    del h.manager.attach_clients
    spaced = h.root / "Application Support" / "versions" / "2.1.287-ab" / "claude"
    spaced.parent.mkdir(parents=True)
    spaced.write_text("x")
    h.cli.bins["2.1.287-spaced"] = str(spaced)
    h.cli.executables[4242] = str(spaced)
    h.cli.executables[4343] = "/usr/bin/python3"
    h.host.titles = {4242: [str(spaced), "attach", "abcdef12"], 4343: ["/usr/bin/python3 /x/claude", "attach", "x"]}
    real = h.cli.binary_version
    h.manager._version_probe = lambda path, env, cwd: OLD if path == str(spaced) else real(path, env, cwd)
    assert h.manager.attach_clients() == [(4242, OLD)]
    h.manager.attach_wait = 0
    assert h.manager.await_attach_clients(NEW) == [4242]


def test_rollout_reports_a_prune_failure_after_its_handoffs(h: Harness) -> None:
    row = h.cli.add()

    def broken():
        raise PermissionError("versions directory not writable")

    h.manager.prune_pinned = broken
    outcome = h.manager.rollout(wait=0)
    assert outcome[row["id"]]["result"] == "replaced"
    assert outcome["pinned_binaries"] == {"result": "prune_failed", "error": "versions directory not writable"}


def test_respawn_step_reports_an_unexpected_error_and_the_flow_goes_on(capsys: pytest.CaptureFixture) -> None:
    from mpclaude.session_supervisor_respawn import _step
    assert _step(lambda: 1.0 / 0.0) == 1
    assert _step(lambda: 4) == 4
    event = json.loads(capsys.readouterr().out.splitlines()[0])
    assert event["event"] == "session_handoff_blocked"
    assert event["reason"] == "unexpected_error"
    assert event["said"].startswith("ZeroDivisionError: ") and "division by zero" in event["said"]
