"""The keeper's folder check: when it resets, when it only reports, and what the alert center reads."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mpcore.tmux import TmuxTarget
from mphost.folder_access import (
    REPORT_NAME,
    FolderAccess,
    check_folder_access,
    guard_folder_access,
    programs_without_file,
    refused_in_tmux,
)
from mphost_fakes import result

BUNDLE = "org.example.host"


def _check(answers, *, retry=True, readable=lambda _path: True, suspects=lambda: ("menu",)):
    calls: list[list[str]] = []
    left = list(answers)

    def runner(argv):
        calls.append(list(argv))
        return result(argv)

    access = check_folder_access(
        BUNDLE, probe=lambda: left.pop(0), home=Path("/home/someone"), retry=retry, suspects=suspects,
        runner=runner, readable=readable, sleep=lambda _seconds: None,
    )
    return access, calls


def test_a_stuck_refusal_is_cleared_for_just_that_folder_and_app() -> None:
    access, calls = _check([("Documents",), ()])
    assert access == FolderAccess("recovered", ("Documents",), ("menu",))
    assert calls == [["/usr/bin/tccutil", "reset", "SystemPolicyDocumentsFolder", BUNDLE]]


def test_nothing_is_reset_while_access_works_or_is_unknown() -> None:
    assert _check([()]) == (FolderAccess("ok"), [])
    assert _check([None]) == (FolderAccess("unknown"), [])


def test_a_missing_grant_is_reported_not_reset() -> None:
    seen = []
    access, calls = _check([("Documents", "Desktop")], readable=lambda path: seen.append(path) or path.name == "Desktop")
    assert access == FolderAccess("missing", ("Documents",)) and calls == []
    assert seen == [Path("/home/someone/Documents"), Path("/home/someone/Desktop")]


def test_a_reset_that_did_not_help_is_not_repeated() -> None:
    access, calls = _check([("Documents", "Desktop"), ("Desktop",)])
    assert access == FolderAccess("stuck", ("Desktop",), ("menu",)) and len(calls) == 2
    access, calls = _check([("Documents",), None])
    assert access.state == "stuck" and access.folders == ("Documents",)
    access, calls = _check([("Documents",)], retry=False)
    assert access.state == "stuck" and calls == []


@pytest.mark.parametrize(("stdout", "rc", "expected"), [
    (b"folder-access-probed\n", 0, ()),
    (b"refused:Downloads\nrefused:Documents\nfolder-access-probed\n", 0, ("Documents", "Downloads")),
    (b"refused:Documents\n", 0, None),
    (b"", 1, None),
])
def test_probe_runs_inside_the_tmux_server(stdout, rc, expected) -> None:
    calls = []

    def runner(argv):
        calls.append(argv)
        return result(argv, stdout=stdout, rc=rc)

    assert refused_in_tmux(TmuxTarget(socket="work"), tmux_bin="/opt/tmux", runner=runner) == expected
    assert calls[0][:4] == ["/opt/tmux", "-L", "work", "run-shell"] and len(calls[0]) == 5
    assert "|| echo" in calls[0][4] and "-d" in calls[0][4]


def test_programs_whose_file_was_deleted_are_named(tmp_path) -> None:
    kept = tmp_path / "kept"
    kept.write_text("")
    table = {1: (0, "/a/kept"), 2: (0, "/a/menu"), 3: (0, "/a/other"), 4: (0, "/a/menu"), 5: (0, "/a/gone")}
    exe = {1: str(kept), 2: None, 3: None, 4: str(tmp_path / "deleted"), 5: None}.get
    charged = {1: 10, 2: 10, 3: 11, 4: 10, 5: 10}.get
    assert programs_without_file(10, table, responsible=charged, exe=exe) == ("gone", "menu")
    assert programs_without_file(None, table, responsible=charged, exe=exe) == ()


def test_reports_reach_the_alert_center_and_steer_the_next_pass(tmp_path) -> None:
    health = tmp_path / "daemon-health"
    asked: list[bool] = []

    def run(access):
        guard_folder_access("Terminal Host", health, check=lambda retry: asked.append(retry) or access, clock=lambda: 5.0)
        return json.loads((health / REPORT_NAME).read_text()) if (health / REPORT_NAME).is_file() else None

    assert run(FolderAccess("unknown")) is None
    report = run(FolderAccess("recovered", ("Documents",)))
    assert (report["status"], report["updated_at"], "title" in report) == ("ok", 5.0, False)
    report = run(FolderAccess("stuck", ("Documents", "Desktop")))
    assert report["status"] == "critical" and "~/Documents、~/Desktop" in report["title"] and "Terminal Host" in report["action"]
    assert run(FolderAccess("unknown"))["status"] == "critical", "no answer is not a recovery"
    assert run(FolderAccess("ok"))["status"] == "ok"
    assert run(FolderAccess("missing", ("Documents",)))["status"] == "critical"
    assert asked == [True, True, True, False, False, True]


def test_report_matches_what_the_alert_center_accepts(tmp_path) -> None:
    probes = pytest.importorskip("mpworkspace.control_panel.alert_probes")
    for state in ("ok", "recovered", "stuck", "missing"):
        guard_folder_access("Host", tmp_path, check=lambda _retry, s=state: FolderAccess(s, ("Documents",)), clock=lambda: 5.0)
        poll = probes._daemon_health_poll(tmp_path, 6.0)
        assert poll.unobserved == () and len(poll.conditions) == (state in ("stuck", "missing"))
