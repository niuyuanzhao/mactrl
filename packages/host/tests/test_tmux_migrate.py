"""Pane-preserving tmux migration on a private socket with a fake anchor job that runs a real `tmux -D`."""

from __future__ import annotations

import os
from pathlib import Path
import secrets
import shutil
import subprocess

import pytest

from mpcore.launchd import LaunchdAdapter, ServiceSpec, render_plist_bytes
from mpcore.process import run_argv

from mphost.settings import TmuxAnchorSettings
from mphost.tmux_migrate import DONE_MARKER, TmuxMigration, note_windows, resume_argv
from mphost_fakes import FakeLaunchctl

TMUX = shutil.which("tmux") or "/opt/homebrew/bin/tmux"
ANCHOR = "/Applications/Example Host.app/Contents/MacOS/example-host"
LABEL = "org.example.tmux-anchor"
RETIRED = "org.example.tmux-retired"
SID = "11111111-2222-3333-4444-555555555555"

pytestmark = pytest.mark.skipif(not os.access(TMUX, os.X_OK), reason="tmux is not installed")


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.sock = f"mp-test-{secrets.token_hex(4)}"
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("TMUX")}
        self.env.update({"SHELL": "/bin/sh", "LANG": "en_US.UTF-8"})
        self.children: list[subprocess.Popen] = []
        self.calls = tmp_path / "calls"
        self.stub = tmp_path / "stub.sh"
        self.stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$(basename "$0")|$*" >> "{self.calls}"\nexec sleep 300\n')
        self.stub.chmod(0o700)
        self.hook = tmp_path / "hook.sh"
        self.hook.write_text(f'#!/bin/sh\nprintf "%s\\n" "hook|$*" >> "{self.calls}"\n')
        self.hook.chmod(0o700)
        self.agents = tmp_path / "agents"
        self.agents.mkdir()
        self.fake = FakeLaunchctl()
        self.fake.on_bootstrap = lambda target, plist: self.start_job(target)
        self.fake.on_start = self.start_job
        self.fake.on_bootout = lambda target: self.stop_job()

    def run(self, argv):
        return run_argv(argv, env=self.env, timeout=10)

    def t(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([TMUX, "-L", self.sock, *args], env=self.env, capture_output=True, text=True, timeout=10)

    def server(self) -> int | None:
        out = self.t("display-message", "-p", "#{pid}")
        return int(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip().isdigit() else None

    def start_job(self, target: str) -> None:
        # The anchor job waits out a foreign server and never kills it; it starts `tmux -D` only on a free socket.
        if target.endswith(LABEL) and not self.fake.fail_start and self.server() is None:
            self.children.append(subprocess.Popen(
                [TMUX, "-L", self.sock, "-f", "/dev/null", "-D"], env=self.env,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            ))

    def stop_job(self) -> None:
        for child in self.children:
            if child.poll() is None:
                child.terminate()

    def settings(self) -> TmuxAnchorSettings:
        return TmuxAnchorSettings(
            label=LABEL, socket=self.sock, session="code", tmux_bin=TMUX, plist_dir=str(self.agents),
            launcher_command=[str(self.stub), "--launcher"],
            resume_command=[str(self.stub), "--enter", "{proj}", "resume", "{sid}"],
            after_migration=[[str(self.hook), "reanchor", "--wait", "10"]],
            retired_labels=[RETIRED],
        )

    def job(self) -> ServiceSpec:
        return ServiceSpec(label=LABEL, program_arguments=[ANCHOR, "--", "/bin/sh", "-c", "exit 0"],
                           keep_alive=True, throttle_interval=10, environment_variables={"LANG": "en_US.UTF-8"},
                           plist_dir=str(self.agents))

    def migrate(self, *, sleep=None):
        adapter = LaunchdAdapter(self.agents, runner=self.fake, uid=501, anchor_executables=[ANCHOR],
                                 force_reload=[LABEL])
        kwargs = {"sleep": sleep} if sleep else {}
        return TmuxMigration(self.settings(), self.job(), adapter=adapter, runner=self.run,
                             hook_runner=self.run, **kwargs).run()

    def foreign_server_with_windows(self, project: Path) -> int:
        self.t("-f", "/dev/null", "new-session", "-d", "-s", "code", "-n", "menu", "sleep 300")
        self.t("new-window", "-d", "-t", "code:3", "-n", "某项目", "-c", str(project), "sleep 300")
        self.t("set-option", "-w", "-t", "code:3", "@sid", SID)
        self.t("set-option", "-w", "-t", "code:3", "@proj", str(project))
        self.t("new-window", "-d", "-t", "code:5", "-n", "monitor", "sleep 300")
        self.t("set-option", "-w", "-t", "code:5", "@tool", "top")
        pid = self.server()
        assert pid is not None
        return pid

    def close(self) -> None:
        socket_path = self.t("display-message", "-p", "#{socket_path}").stdout.strip()
        self.t("kill-server")
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
        if socket_path.endswith("/" + self.sock):
            Path(socket_path).unlink(missing_ok=True)


@pytest.fixture
def harness(tmp_path: Path):
    h = Harness(tmp_path)
    try:
        yield h
    finally:
        h.close()


def test_migration_moves_server_to_anchor_job_and_reopens_windows_by_sid(harness: Harness) -> None:
    project = harness.tmp / "项目 a'b"
    project.mkdir()
    old = harness.foreign_server_with_windows(project)
    (harness.agents / f"{RETIRED}.plist").write_bytes(b"retired definition")
    harness.fake.jobs[f"gui/501/{RETIRED}"] = 999

    report = harness.migrate()

    assert report.ok and report.failure is None, report.log
    assert report.log[-1] == DONE_MARKER
    assert report.old_server == old and report.new_server not in (None, old)
    assert report.new_server == harness.children[-1].pid, "the new server must be the anchor job's own child"
    assert report.anchor_pid == harness.fake.jobs[f"gui/501/{LABEL}"]
    window = harness.t("display-message", "-p", "-t", "code:3", "#{window_name}|#{@sid}|#{@proj}").stdout.strip()
    assert window == f"某项目|{SID}|{project}"
    rows = harness.t("list-windows", "-t", "code", "-F", "#{window_index}|#{window_name}|#{@launcher}").stdout.splitlines()
    assert rows == ["0|menu|1", "3|某项目|"], "permanent home window 0 stays anchored and tool windows are not reopened"
    calls = harness.calls.read_text()
    assert f"stub.sh|--enter {project} resume {SID}" in calls
    assert "hook|reanchor --wait 10" in calls
    assert (harness.agents / f"{LABEL}.plist").read_bytes() == render_plist_bytes(harness.job())
    assert not (harness.agents / f"{RETIRED}.plist").exists()
    assert report.retired == [(RETIRED, "keeper until nothing is charged to its anchor")]

    # A second run (the server is now the job's child) still converges without duplicating the window.
    again = harness.migrate()
    assert again.ok, again.log
    assert again.new_server not in (None, report.new_server)
    sids = harness.t("list-windows", "-t", "code", "-F", "#{@sid}").stdout.split()
    assert sids.count(SID) == 1, again.log


def test_ensure_job_running_preserves_existing_mactrl_env_vars(harness: Harness) -> None:
    """S-44: TmuxMigration._ensure_job_running preserves MACTRL_* env vars already on the tmux plist."""
    import plistlib

    plist_path = harness.agents / f"{LABEL}.plist"
    enriched = harness.job().model_copy(
        update={
            "environment_variables": {
                **harness.job().environment_variables,
                "MACTRL_STATE_DIR": str(harness.tmp / "state"),
                "MACTRL_CACHE_DIR": str(harness.tmp / "cache"),
                "MACTRL_CONFIG_DIR": str(harness.tmp / "config"),
            }
        }
    )
    plist_path.write_bytes(render_plist_bytes(enriched))

    # Even when the passed ServiceSpec omits MACTRL_*, _ensure_job_running preserves them on disk.
    adapter = LaunchdAdapter(harness.agents, runner=harness.fake, uid=501, anchor_executables=[ANCHOR],
                             force_reload=[LABEL])
    mig = TmuxMigration(harness.settings(), harness.job(), adapter=adapter, runner=harness.run,
                        hook_runner=harness.run, sleep=lambda _t: None)
    harness.fake.jobs[f"gui/501/{LABEL}"] = 4321
    assert mig._ensure_job_running() is True
    after = plistlib.loads(plist_path.read_bytes())
    assert after["EnvironmentVariables"]["MACTRL_STATE_DIR"] == str(harness.tmp / "state")
    assert after["EnvironmentVariables"]["MACTRL_CACHE_DIR"] == str(harness.tmp / "cache")
    assert after["EnvironmentVariables"]["MACTRL_CONFIG_DIR"] == str(harness.tmp / "config")

    # P0-12 (S-44 residual): when the on-disk plist is unloaded and _load_job() runs, MACTRL_* MUST still be preserved.
    harness.fake.jobs.pop(f"gui/501/{LABEL}", None)
    mig._load_job()
    reloaded = plistlib.loads(plist_path.read_bytes())
    assert reloaded["EnvironmentVariables"]["MACTRL_STATE_DIR"] == str(harness.tmp / "state")
    assert reloaded["EnvironmentVariables"]["MACTRL_CACHE_DIR"] == str(harness.tmp / "cache")
    assert reloaded["EnvironmentVariables"]["MACTRL_CONFIG_DIR"] == str(harness.tmp / "config")



def test_reopen_skips_sessions_that_already_have_a_window(harness: Harness) -> None:
    project = harness.tmp / "proj"
    project.mkdir()
    harness.foreign_server_with_windows(project)
    adapter = LaunchdAdapter(harness.agents, runner=harness.fake, uid=501, anchor_executables=[ANCHOR])
    migration = TmuxMigration(harness.settings(), harness.job(), adapter=adapter, runner=harness.run)
    listing = harness.t("list-windows", "-t", "code", "-F", "#{window_index}\t#{window_name}\t#{@sid}\t#{@proj}\t#{@tool}")
    migration._reopen(note_windows(listing.stdout))
    assert migration.report.already_open == ["某项目"] and migration.report.reopened == []
    assert harness.t("list-windows", "-t", "code", "-F", "#{@sid}").stdout.split().count(SID) == 1


def test_job_that_cannot_run_leaves_the_old_server_alone(harness: Harness) -> None:
    project = harness.tmp / "proj"
    project.mkdir()
    old = harness.foreign_server_with_windows(project)
    harness.fake.fail_start = True

    report = harness.migrate(sleep=lambda seconds: None)

    assert not report.ok and "not running" in (report.failure or "")
    assert harness.server() == old
    assert "kill-server" not in " ".join(" ".join(c) for c in harness.fake.calls)
    names = harness.t("list-windows", "-t", "code", "-F", "#{window_name}").stdout.split()
    assert names == ["menu", "某项目", "monitor"]


def test_window_parsing_and_resume_substitution() -> None:
    noted = note_windows(f"1\tmenu\t\t\t\n3\tproj\t{SID}\t/p q\t\nbad line\n")
    assert [w.index for w in noted] == ["1", "3"]
    assert resume_argv(["x", "--enter", "{proj}", "resume", "{sid}"], noted[1]) == ["x", "--enter", "/p q", "resume", SID]
    with pytest.raises(ValueError):
        TmuxAnchorSettings(resume_command=["x", "{sid}"])
