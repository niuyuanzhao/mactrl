"""Escaped-dependent counting, tmux tree ownership, retired app removal and the keeper handover."""

from __future__ import annotations

import os
from pathlib import Path
import plistlib

from mpcore.launchd import LaunchdAdapter, default_dependents_probe

from mphost.anchors import (
    DependentsSummary,
    escaped_dependents,
    process_table,
    remove_retired_app,
    responsible_pid,
    summarize_dependents,
    tmux_tree_owner,
    tree_descendants,
)
from mphost.keeper import keeper_step
from mphost_fakes import FakeLaunchctl, result

# pid: (ppid, comm). Anchor 100 started tmux 110 (pane shell 111); worker 200 escaped to launchd.
TABLE = {
    100: (1, "/Apps/Host.app/Contents/MacOS/host"),
    110: (100, "/opt/homebrew/bin/tmux"),
    111: (110, "/bin/zsh"),
    200: (1, "/usr/local/bin/claude"),
    201: (1, "/usr/local/bin/claude"),
    300: (1, "/usr/bin/other"),
}
CHARGED = {100: 100, 110: 100, 111: 100, 200: 100, 201: 100, 300: 300}


def test_escaped_dependents_exclude_the_anchor_tree() -> None:
    found = escaped_dependents(100, TABLE, CHARGED.get)
    assert sorted(found) == [(200, "claude"), (201, "claude")]
    summary = summarize_dependents(100, TABLE, CHARGED.get)
    assert summary == DependentsSummary(anchor=100, count=2, by_name={"claude": 2})
    assert summarize_dependents(None, TABLE, CHARGED.get).count == 0


def test_dependents_probe_reads_a_fresh_process_table() -> None:
    def runner(argv):
        assert argv == ["/bin/ps", "-xo", "pid=,ppid=,comm="]
        return result(argv, stdout=b"".join(f"{p} {pp} {c}\n".encode() for p, (pp, c) in TABLE.items()) + b"junk\n")

    assert process_table(runner) == TABLE
    assert default_dependents_probe(runner, CHARGED.get)("org.example.web", 100) == 2
    assert default_dependents_probe(lambda argv: result(argv, rc=1))("org.example.web", 100) == 1


def test_tmux_tree_owner_states() -> None:
    assert tmux_tree_owner(None, [100]).state == "none"
    assert tmux_tree_owner(110, [100, None], responsible=CHARGED.get).charged_pid == 100
    other = tmux_tree_owner(110, [555], responsible=CHARGED.get, table=TABLE)
    assert (other.state, other.charged_pid, other.charged_name) == ("unanchored", 100, "host")


def test_responsible_pid_answers_for_a_live_process() -> None:
    assert isinstance(responsible_pid(os.getpid()), int)


def _app(root: Path, name: str, bundle_id: str) -> Path:
    app = root / "Applications" / name
    (app / "Contents" / "MacOS").mkdir(parents=True)
    with (app / "Contents" / "Info.plist").open("wb") as handle:
        plistlib.dump({"CFBundleIdentifier": bundle_id}, handle)
    return app


def test_remove_retired_app_only_when_unused_and_withdraws_access_first(tmp_path: Path) -> None:
    app = _app(tmp_path, "Old Host.app", "org.example.old-host")
    inside = os.path.realpath(app) + "/Contents/MacOS/old-host"
    exe = {7: inside, 8: inside, 9: "/bin/zsh"}.get
    resets: list[str] = []

    def reset(bundle_id: str) -> bool:
        resets.append(bundle_id)
        return True

    applications = tmp_path / "Applications"
    assert remove_retired_app(app, keep=7, applications_dir=applications, table={7: (1, ""), 8: (1, ""), 9: (1, "")},
                              exe=exe, reset=reset) == "in use by 1"
    assert remove_retired_app(tmp_path / "Elsewhere.app", keep=None, applications_dir=applications, table={},
                              exe=exe, reset=reset) == "refused"
    assert app.is_dir() and resets == []
    assert remove_retired_app(app, keep=7, applications_dir=applications, table={7: (1, ""), 9: (1, "")},
                              exe=exe, reset=reset) == "removed"
    assert resets == ["org.example.old-host"] and not app.exists()
    app = _app(tmp_path, "Old Host.app", "org.example.old-host")
    assert remove_retired_app(app, keep=7, applications_dir=applications, table={7: (1, "")}, exe=exe,
                              reset=lambda _: False) == "removed; access entry left"


def _keeper(fake: FakeLaunchctl, tmp_path: Path, *, counts: dict[int, int], exe: dict[int, str]):
    removed: list[tuple[str, int]] = []
    adapter = LaunchdAdapter(tmp_path, runner=fake, uid=501, managed_labels=["org.example.retired"])
    outcomes = keeper_step(
        ["org.example.retired"], "org.example.successor", adapter=adapter,
        dependents=lambda pid: DependentsSummary(pid, counts.get(pid, 0), {"claude": counts.get(pid, 0)}),
        executable_of=exe.get, successor_app=tmp_path / "Applications" / "New Host.app",
        remove_app=lambda app, keep: removed.append((app, keep)) or "removed",
    )
    return outcomes, removed


def test_keeper_waits_for_successor_and_dependents_before_booting_out(tmp_path: Path) -> None:
    fake = FakeLaunchctl()
    fake.jobs["gui/501/org.example.retired"] = 50
    outcomes, _ = _keeper(fake, tmp_path, counts={50: 2}, exe={})
    assert outcomes[0].state == "waiting-successor"
    fake.jobs["gui/501/org.example.successor"] = 60
    outcomes, _ = _keeper(fake, tmp_path, counts={50: 2}, exe={})
    assert (outcomes[0].state, "claude x2" in outcomes[0].detail) == ("keeping", True)
    assert "gui/501/org.example.retired" in fake.jobs
    old_app = str(tmp_path / "Applications" / "Old Host.app")
    outcomes, removed = _keeper(fake, tmp_path, counts={}, exe={50: old_app + "/Contents/MacOS/old-host"})
    assert outcomes[0].state == "retired" and removed == [(old_app, 50)]
    assert "gui/501/org.example.retired" not in fake.jobs
    outcomes, _ = _keeper(fake, tmp_path, counts={}, exe={})
    assert outcomes[0].state == "gone"


def test_keeper_never_removes_the_app_shared_with_the_successor(tmp_path: Path) -> None:
    fake = FakeLaunchctl()
    fake.jobs["gui/501/org.example.retired"] = 50
    fake.jobs["gui/501/org.example.successor"] = 60
    shared = str(tmp_path / "Applications" / "New Host.app") + "/Contents/MacOS/host"
    outcomes, removed = _keeper(fake, tmp_path, counts={}, exe={50: shared})
    assert outcomes[0].state == "retired" and removed == []


def test_keeper_refuses_to_bootout_retired_anchor_hosting_live_tmux_with_zero_escaped_dependents(tmp_path: Path) -> None:
    # Regression for the cutover race: successor is loaded before tmux-migrate stops the
    # legacy tmux server, which is a direct child of the retired anchor (0 escaped dependents).
    fake = FakeLaunchctl()
    fake.jobs["gui/501/org.example.retired"] = 100
    fake.jobs["gui/501/org.example.successor"] = 60
    live_table = {
        100: (1, "/Apps/Host.app/Contents/MacOS/host"),
        110: (100, "/opt/homebrew/bin/tmux"),
        111: (110, "/bin/zsh"),
    }
    charged = {100: 100, 110: 100, 111: 100}
    assert summarize_dependents(100, live_table, charged.get).count == 0
    assert sorted(tree_descendants(100, live_table)) == [(110, "tmux"), (111, "zsh")]

    adapter = LaunchdAdapter(tmp_path, runner=fake, uid=501, managed_labels=["org.example.retired"])
    outcomes = keeper_step(
        ["org.example.retired"], "org.example.successor",
        adapter=adapter,
        dependents=lambda pid: summarize_dependents(pid, live_table, charged.get),
        executable_of=lambda pid: None,
        successor_app=tmp_path / "Applications" / "New Host.app",
        remove_app=lambda app, keep: "removed",
        descendants=lambda pid: tree_descendants(pid, live_table),
        tmux_owner_pid=lambda: 100,
    )
    assert outcomes[0].state == "keeping"
    assert "gui/501/org.example.retired" in fake.jobs
    assert not any(call[1] == "bootout" for call in fake.calls)

    # Even if tmux_owner_pid is not supplied, live descendants inside the anchor tree still block bootout.
    outcomes2 = keeper_step(
        ["org.example.retired"], "org.example.successor",
        adapter=adapter,
        dependents=lambda pid: summarize_dependents(pid, live_table, charged.get),
        executable_of=lambda pid: None,
        successor_app=tmp_path / "Applications" / "New Host.app",
        remove_app=lambda app, keep: "removed",
        descendants=lambda pid: tree_descendants(pid, live_table),
    )
    assert outcomes2[0].state == "keeping" and "tmux x1" in outcomes2[0].detail
    assert "gui/501/org.example.retired" in fake.jobs

