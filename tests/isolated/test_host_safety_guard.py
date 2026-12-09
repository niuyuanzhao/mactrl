"""The root conftest host-safety guard refuses live-host side effects before they execute."""

from __future__ import annotations

import os
import signal
import subprocess
import sys

import pytest


@pytest.mark.parametrize("argv", [
    ["killall", "Squirrel"],
    ["/usr/bin/pkill", "-f", "x"],
    ["launchctl", "kickstart", "-k", "gui/501/com.local.workspace"],
    ["launchctl", "bootout", "gui/501/x"],
    ["/opt/homebrew/bin/brew", "install", "x"],
    ["brew", "bundle", "--file=-"],
    ["docker", "compose", "-f", "a.yaml", "up", "-d"],
    ["docker", "--context", "orbstack", "rmi", "vpnbox"],
    ["docker", "context", "use", "default"],
    ["tmux", "-L", "claude", "kill-session", "-t", "=shell"],
    ["env", "A=1", "tmux", "-Lclaude", "ls"],
    ["defaults", "write", "com.x", "k", "v"],
    ["/System/Library/Frameworks/CoreServices.framework/lsregister", "-f", "/Applications/X.app"],
    ["open", "https://example.invalid"],
    ["osascript", "-e", "display notification \"x\""],
    ["sudo", "true"],
])
def test_live_host_commands_are_denied(host_guard, argv: list[str]) -> None:
    assert host_guard.denial_reason(argv, env={"TMUX_TMPDIR": "/tmp/x"}) is not None


@pytest.mark.parametrize("argv", [
    ["launchctl", "print", "gui/501"],
    ["brew", "list", "--formula"],
    ["brew", "bundle", "dump", "--file=-"],
    ["docker", "compose", "-f", "a.yaml", "config", "--quiet"],
    ["docker", "image", "inspect", "vpnbox:latest"],
    ["docker", "context", "show"],
    ["tmux", "-S", "/tmp/x/sock", "kill-server"],
    ["tmux", "-L", "mp-test", "ls"],
    ["tmux", "-V"],
    ["lsregister", "-dump"],
    ["/bin/ps", "-o", "etime=", "-p", "1"],
    ["git", "status"],
])
def test_read_only_and_private_commands_are_allowed(host_guard, argv: list[str]) -> None:
    assert host_guard.denial_reason(argv, env={"TMUX_TMPDIR": "/tmp/x"}) is None


def test_implicit_tmux_server_is_denied(host_guard) -> None:
    assert host_guard.denial_reason(["tmux", "ls"], env={}) is not None
    assert host_guard.denial_reason(["tmux", "ls"], env={"TMUX": "/tmp/s,1,0", "TMUX_TMPDIR": "/tmp/x"}) is not None


def test_shell_strings_are_split_into_commands(host_guard) -> None:
    assert host_guard.denial_reason("echo hi && killall Dock", shell=True) == "killall"
    assert host_guard.denial_reason("true; launchctl kickstart gui/0/x", shell=True) == "launchctl kickstart"
    assert host_guard.denial_reason("a|pkill -f b", shell=True) == "pkill"
    assert host_guard.denial_reason("echo hi | cat", shell=True) is None


def test_denied_launch_raises_before_executing(host_guard) -> None:
    with pytest.raises(host_guard.error):
        subprocess.run(["killall", "mp_no_such_process_zz"], check=False)
    with pytest.raises(host_guard.error):
        subprocess.run("true; launchctl kickstart gui/0/mp.no.such.label", shell=True, check=False)


def test_signal_to_a_preexisting_process_is_refused(host_guard) -> None:
    with pytest.raises(host_guard.error):
        os.kill(1, signal.SIGCONT)


def test_test_spawned_processes_stay_signallable() -> None:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        os.kill(child.pid, signal.SIGTERM)
        assert child.wait(timeout=10) == -signal.SIGTERM
    finally:
        if child.poll() is None:
            child.kill()
