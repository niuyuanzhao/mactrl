"""Isolated tests for mpclaude.tmux_server and packaged native-selection assets."""

from __future__ import annotations

from collections.abc import Sequence
import json
import os
from pathlib import Path
import sys

import pytest

import mpclaude.tmux_server as tmux_server
from mpclaude.tmux_server import (
    DEFAULT_TMUX_BIN,
    build_tmux_foreground_argv,
    ensure_tmux_server,
    main,
    main_config_path,
    native_selection_config_path,
)
from mpcore.process import ProcessResult


def _proc(argv: Sequence[str], *, code: int = 0, stdout: bytes = b"", stderr: bytes = b"", timed_out: bool = False) -> ProcessResult:
    return ProcessResult(
        argv=list(argv),
        returncode=None if timed_out else code,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        duration_ms=1.0,
    )


def test_build_tmux_foreground_argv_and_strict_validation(tmp_path: Path) -> None:
    assert build_tmux_foreground_argv("ws-sock") == [DEFAULT_TMUX_BIN, "-L", "ws-sock", "-D"]

    conf = tmp_path / "tmux.conf"
    assert build_tmux_foreground_argv("ws-sock", config_path=conf, tmux_bin="/usr/bin/tmux") == [
        "/usr/bin/tmux",
        "-L",
        "ws-sock",
        "-f",
        str(conf),
        "-D",
    ]

    for bad_socket in (
        "",
        "   ",
        "bad\x00sock",
        "default",
        "-flag",
        ".hidden",
        "../escape",
        "a/b",
        "a\\b",
        "a..b",
        "sock name",
        "sock\nname",
        "a" * 65,
    ):
        with pytest.raises(ValueError):
            build_tmux_foreground_argv(bad_socket)

    for bad_bin in ("", "  /usr/bin/tmux", "/usr/bin/tmux ", "-tmux", "/usr/bin/tmux\x00", "/usr/bin/tmux\n"):
        with pytest.raises(ValueError):
            build_tmux_foreground_argv("ws-sock", tmux_bin=bad_bin)

    for bad_conf in ("", "-", "-f", ".", "..", "/", "bad\x00.conf", str(tmp_path) + "/"):
        with pytest.raises(ValueError):
            build_tmux_foreground_argv("ws-sock", config_path=bad_conf)


def test_ensure_tmux_server_never_kills_or_recreates_when_live_and_preserves_colon_sessions(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    conf = tmp_path / "tmux.conf"
    conf.write_text("set -g status on\n", encoding="utf-8")

    def runner(argv: Sequence[str]) -> ProcessResult:
        calls.append(list(argv))
        if "display-message" in argv:
            return _proc(argv, code=0, stdout=b"4242\n")
        return _proc(argv, code=0, stdout=b"code\nproj:sub:1\nshell\n")

    result = ensure_tmux_server(
        "isolated-sock",
        config_path=conf,
        tmux_bin="/opt/homebrew/bin/tmux",
        runner=runner,
        create_session="code",
    )
    assert result["running"] is True
    assert result["created"] is False
    assert result["server_pid"] == 4242
    assert result["sessions"] == ["code", "proj:sub:1", "shell"]
    assert calls == [
        ["/opt/homebrew/bin/tmux", "-L", "isolated-sock", "display-message", "-p", "--", "#{pid}"],
        ["/opt/homebrew/bin/tmux", "-L", "isolated-sock", "list-sessions", "-F", "#{session_name}"],
    ]
    # Guarantee no destructive tmux subcommand was ever emitted.
    assert all("kill-server" not in cmd and "kill-session" not in cmd and "new-session" not in cmd for cmd in calls)


def test_ensure_tmux_server_rejects_bad_session_names_and_invalid_config_paths(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def runner(argv: Sequence[str]) -> ProcessResult:
        calls.append(list(argv))
        return _proc(argv, code=1)

    for bad_session in ("", "   ", "-leading", "a:b", "a;b", "bad\x00s", "bad\ns"):
        with pytest.raises(ValueError):
            ensure_tmux_server("safe-sock", runner=runner, create_session=bad_session)

    # Missing config file
    with pytest.raises(ValueError, match="exist"):
        ensure_tmux_server("safe-sock", config_path=tmp_path / "missing.conf", runner=runner)

    # Directory config file
    dir_conf = tmp_path / "conf-dir"
    dir_conf.mkdir()
    with pytest.raises(ValueError, match="regular file"):
        ensure_tmux_server("safe-sock", config_path=dir_conf, runner=runner)

    # Symlink config file
    real_conf = tmp_path / "real.conf"
    real_conf.write_text("# conf\n", encoding="utf-8")
    link_conf = tmp_path / "link.conf"
    link_conf.symlink_to(real_conf)
    with pytest.raises(ValueError, match="symlink"):
        ensure_tmux_server("safe-sock", config_path=link_conf, runner=runner)

    # FIFO config file
    fifo_conf = tmp_path / "fifo.conf"
    os.mkfifo(fifo_conf)
    with pytest.raises(ValueError, match="regular file"):
        ensure_tmux_server("safe-sock", config_path=fifo_conf, runner=runner)

    # None of the invalid arguments should ever invoke tmux.
    assert calls == []


def test_ensure_tmux_server_timeout_raises_without_spawning_new_session() -> None:
    calls: list[list[str]] = []

    def timeout_runner(argv: Sequence[str]) -> ProcessResult:
        calls.append(list(argv))
        return _proc(argv, timed_out=True)

    with pytest.raises(RuntimeError, match="Timed out"):
        ensure_tmux_server("busy-sock", runner=timeout_runner, create_session="code")
    assert len(calls) == 1
    assert "display-message" in calls[0]
    assert all("new-session" not in cmd for cmd in calls)


def test_ensure_tmux_server_absent_without_create_session_is_read_only() -> None:
    calls: list[list[str]] = []

    def runner(argv: Sequence[str]) -> ProcessResult:
        calls.append(list(argv))
        return _proc(argv, code=1, stderr=b"no server running")

    result = ensure_tmux_server("absent-sock", runner=runner)
    assert result["running"] is False
    assert result["created"] is False
    assert result["sessions"] == []
    assert len(calls) == 1
    assert calls[0][3] == "display-message"


def test_ensure_tmux_server_creates_initial_session_only_when_absent_and_requested(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    conf = tmp_path / "tmux.conf"
    conf.write_text("set -g status on\n", encoding="utf-8")

    def runner(argv: Sequence[str]) -> ProcessResult:
        calls.append(list(argv))
        if "display-message" in argv:
            return _proc(argv, code=1, stderr=b"no server running")
        return _proc(argv, code=0)

    result = ensure_tmux_server(
        "new-sock",
        config_path=conf,
        tmux_bin="/opt/homebrew/bin/tmux",
        runner=runner,
        create_session="code",
    )
    assert result["running"] is True
    assert result["created"] is True
    assert result["sessions"] == ["code"]
    assert calls[0] == ["/opt/homebrew/bin/tmux", "-L", "new-sock", "display-message", "-p", "--", "#{pid}"]
    create_cmd = calls[1]
    assert create_cmd[:8] == ["/opt/homebrew/bin/tmux", "-L", "new-sock", "-f", str(conf), "new-session", "-d", "-s"]
    assert create_cmd[8] == "code"
    assert "-e" in create_cmd and any(part.startswith("MP_PYTHON=") for part in create_cmd)
    menu_idx = create_cmd.index("-n")
    assert create_cmd[menu_idx + 1] == "menu"
    assert create_cmd[menu_idx + 2].endswith("--launcher")
    assert "run-shell" in create_cmd and "=code:0" in create_cmd and "@launcher 1" in create_cmd[-1]


def test_main_dry_run_and_ensure_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    conf = tmp_path / "tmux.conf"
    rc_dry = main(["--socket", "dry-sock", "--config", str(conf), "--dry-run", "--json"])
    assert rc_dry == 0
    dry_payload = json.loads(capsys.readouterr().out)
    assert dry_payload["argv"] == [DEFAULT_TMUX_BIN, "-L", "dry-sock", "-f", str(conf), "-D"]

    def live_runner(argv: Sequence[str]) -> ProcessResult:
        return _proc(argv, code=0, stdout=b"main\n")

    rc_ensure = main(
        ["--socket", "live-sock", "--ensure-only", "--json"],
        runner=live_runner,
    )
    assert rc_ensure == 0
    ensure_payload = json.loads(capsys.readouterr().out)
    assert ensure_payload["running"] is True
    assert ensure_payload["sessions"] == ["main"]

    def absent_runner(argv: Sequence[str]) -> ProcessResult:
        return _proc(argv, code=1)

    rc_missing = main(
        ["--socket", "missing-sock", "--ensure-only", "--json"],
        runner=absent_runner,
    )
    assert rc_missing == 1
    missing_payload = json.loads(capsys.readouterr().out)
    assert missing_payload["running"] is False

    # Empty --config "" via CLI must be rejected rather than turning into Path(".").
    rc_empty_conf = main(["--socket", "dry-sock", "--config", "", "--dry-run", "--json"])
    assert rc_empty_conf == 1
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["status"] == "error"


def test_main_foreground_waits_out_existing_server_and_timeouts_before_exec(tmp_path: Path) -> None:
    conf = tmp_path / "tmux.conf"
    conf.write_text("set -g status on\n", encoding="utf-8")
    outcomes: list[tuple[bool, int]] = [(False, 0), (True, 0), (False, 1)]
    probes: list[list[str]] = []
    sleeps: list[float] = []
    exec_calls: list[tuple[str, list[str]]] = []

    def runner(argv: Sequence[str]) -> ProcessResult:
        probes.append(list(argv))
        timed_out, code = outcomes.pop(0) if outcomes else (False, 1)
        return _proc(argv, code=code, stdout=b"shell\n" if (not timed_out and code == 0) else b"", timed_out=timed_out)

    def fake_exec(exe: str, argv: Sequence[str]) -> None:
        exec_calls.append((exe, list(argv)))

    rc = main(
        ["--socket", "wait-sock", "--config", str(conf), "--wait-interval", "0.25"],
        runner=runner,
        exec_fn=fake_exec,
        sleep_fn=sleeps.append,
    )
    assert rc == 0
    assert len(probes) == 3
    assert sleeps == [0.25, 0.25]
    assert exec_calls == [(DEFAULT_TMUX_BIN, [DEFAULT_TMUX_BIN, "-L", "wait-sock", "-f", str(conf), "-D"])]
    assert all("kill-server" not in cmd for cmd in probes)


def test_main_foreground_never_execs_when_probe_keeps_timing_out(tmp_path: Path) -> None:
    conf = tmp_path / "tmux.conf"
    conf.write_text("set -g status on\n", encoding="utf-8")
    exec_calls: list[tuple[str, list[str]]] = []
    sleeps: list[float] = []

    rc = main(
        ["--socket", "busy-sock", "--config", str(conf), "--wait-interval", "0.1"],
        runner=lambda argv: _proc(argv, timed_out=True),
        exec_fn=lambda exe, argv: exec_calls.append((exe, list(argv))),
        sleep_fn=sleeps.append,
        max_wait_polls=2,
    )
    assert rc == 1
    assert sleeps == [0.1, 0.1]
    assert exec_calls == []


def test_main_foreground_rejects_missing_config_before_waiting_or_exec(tmp_path: Path) -> None:
    probes: list[list[str]] = []
    exec_calls: list[tuple[str, list[str]]] = []

    rc = main(
        ["--socket", "wait-sock", "--config", str(tmp_path / "missing.conf")],
        runner=lambda argv: probes.append(list(argv)) or _proc(argv, code=1),
        exec_fn=lambda exe, argv: exec_calls.append((exe, list(argv))),
    )
    assert rc == 1
    assert probes == []
    assert exec_calls == []


def test_main_default_exec_strips_tmux_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,123,0")
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setenv("KEEP_ME_TEST_VAR", "ok")

    captured: list[tuple[str, list[str], dict[str, str]]] = []

    def fake_execve(exe: str, argv: list[str], env: dict[str, str]) -> None:
        captured.append((exe, list(argv), dict(env)))

    monkeypatch.setattr(tmux_server.os, "execve", fake_execve)

    rc = main(
        ["--socket", "clean-sock"],
        runner=lambda argv: _proc(argv, code=1),
    )
    assert rc == 0
    assert len(captured) == 1
    exe, argv, env = captured[0]
    assert exe == DEFAULT_TMUX_BIN
    assert argv == [DEFAULT_TMUX_BIN, "-L", "clean-sock", "-f", str(main_config_path()), "-D"]
    assert "TMUX" not in env
    assert "TMUX_PANE" not in env
    assert env.get("KEEP_ME_TEST_VAR") == "ok"
    assert env.get("MP_PYTHON") is not None
    assert Path(env["MP_PYTHON"]).resolve() == Path(sys.executable).resolve()
    # Parent process environment must not be mutated.
    assert os.environ.get("TMUX") == "/tmp/tmux-1000/default,123,0"
    assert os.environ.get("TMUX_PANE") == "%1"


def test_main_foreground_respects_max_wait_polls_without_exec() -> None:
    exec_calls: list[tuple[str, list[str]]] = []
    sleeps: list[float] = []

    rc = main(
        ["--socket", "busy-sock", "--wait-interval", "0.1"],
        runner=lambda argv: _proc(argv, code=0, stdout=b"shell\n"),
        exec_fn=lambda exe, argv: exec_calls.append((exe, list(argv))),
        sleep_fn=sleeps.append,
        max_wait_polls=2,
    )
    assert rc == 1
    assert sleeps == [0.1, 0.1]
    assert exec_calls == []


def test_main_config_path_is_the_packaged_default_for_dry_run_and_ensure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conf = main_config_path()
    assert conf.is_file() and not conf.is_symlink()
    assert conf.name == "tmux.conf"
    assert conf.parent == native_selection_config_path().parent

    # Without --config the foreground argv loads the packaged file, like the legacy -f <conf>.
    assert main(["--socket", "dflt-sock", "--dry-run", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["config"] == str(conf)
    assert payload["argv"] == [DEFAULT_TMUX_BIN, "-L", "dflt-sock", "-f", str(conf), "-D"]

    # --ensure-only also creates the initial session with the packaged file.
    calls: list[list[str]] = []

    def runner(argv: Sequence[str]) -> ProcessResult:
        calls.append(list(argv))
        return _proc(argv, code=1) if "display-message" in argv else _proc(argv, code=0)

    assert main(["--socket", "dflt-sock", "--ensure-only", "--create-session", "code"], runner=runner) == 0
    assert calls[-1][:9] == [DEFAULT_TMUX_BIN, "-L", "dflt-sock", "-f", str(conf), "new-session", "-d", "-s", "code"]
    menu_idx = calls[-1].index("-n")
    assert calls[-1][menu_idx + 1] == "menu" and calls[-1][menu_idx + 2].endswith("--launcher")
    assert "run-shell" in calls[-1] and "=code:0" in calls[-1] and "remain-on-exit on" in calls[-1][-1]

    # An explicit --config still wins over the default.
    other = tmp_path / "other.conf"
    assert main(["--socket", "dflt-sock", "--config", str(other), "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["argv"][3:5] == ["-f", str(other)]


def test_native_selection_config_assets_are_packaged_clean_english_and_protocol_v2() -> None:
    main_conf = native_selection_config_path()
    clear_conf = main_conf.parent / "tmux-native-selection-clear.conf"
    forget_conf = main_conf.parent / "tmux-native-selection-forget.conf"

    assert main_conf.is_file()
    assert clear_conf.is_file()
    assert forget_conf.is_file()

    main_text = main_conf.read_text(encoding="utf-8")
    clear_text = clear_conf.read_text(encoding="utf-8")
    forget_text = forget_conf.read_text(encoding="utf-8")

    # Required protocol markers, key bindings, hook slots, and status/border releases.
    assert "set-option -s @cs_web_selection_protocol 2" in main_text
    assert 'set-option -s user-keys[971] "\\e[777;971~"' in main_text
    assert 'set-option -s user-keys[972] "\\e[777;972~"' in main_text
    assert "bind-key -T root User971" in main_text
    assert "bind-key -T prefix User972" in main_text
    for hook in (
        "after-copy-mode[71]",
        "pane-mode-changed[71]",
        "client-attached[71]",
        "client-session-changed[71]",
        "client-detached[71]",
        "client-closed[71]",
    ):
        assert hook in main_text
    for target in (
        "MouseDragEnd1Status",
        "MouseDragEnd1StatusDefault",
        "MouseDragEnd1StatusLeft",
        "MouseDragEnd1StatusRight",
        "MouseDragEnd1Border",
    ):
        for table in ("root", "copy-mode", "copy-mode-vi"):
            assert f"bind-key -T {table} {target}" in main_text

    assert "send-keys -t '#{@cs_web_retained}' -X cancel" in clear_text
    assert "set-option -su @cs_web_retained" in forget_text
    assert "set-option -su @cs_web_retained_covered" in forget_text

    # Clean English open-source standard: ASCII-only (no leftover non-ASCII comments) and no personal paths.
    for text in (main_text, clear_text, forget_text):
        assert text.isascii()
        assert "/Users/" not in text
        assert "MacOSConfigs" not in text


def test_ensure_tmux_server_detects_zero_session_daemon_without_spawning(tmp_path: Path) -> None:
    """S-46/D-20: an empty foreground `tmux -D` server (0 sessions) answers display-message and is not replaced."""
    calls: list[list[str]] = []
    conf = tmp_path / "tmux.conf"
    conf.write_text("set -g status on\n", encoding="utf-8")

    def runner(argv: Sequence[str]) -> ProcessResult:
        calls.append(list(argv))
        if "display-message" in argv:
            return _proc(argv, code=0, stdout=b"9001\n")
        if "list-sessions" in argv:
            return _proc(argv, code=1, stderr=b"no sessions")
        raise AssertionError(f"unexpected command: {argv}")

    result = ensure_tmux_server(
        "claude",
        config_path=conf,
        runner=runner,
        create_session="code",
        anchor_label="org.macos-platform.tmux",
    )
    assert result["running"] is True
    assert result["created"] is False
    assert result["server_pid"] == 9001
    assert result["sessions"] == []
    assert all("new-session" not in cmd and "launchctl" not in cmd[0] for cmd in calls)


@pytest.mark.parametrize("has_pid,expected_signal", [
    (True, ["kill", "SIGHUP"]),
    (False, ["kickstart"]),
])
def test_ensure_tmux_server_kicks_loaded_anchor_and_never_hijacks_socket(
    tmp_path: Path, has_pid: bool, expected_signal: list[str]
) -> None:
    """S-46/D-20: when org.macos-platform.tmux is loaded, signal/kickstart+wait and never spawn new-session."""
    calls: list[list[str]] = []
    sleeps: list[float] = []
    probe_count = 0
    conf = tmp_path / "tmux.conf"
    conf.write_text("set -g status on\n", encoding="utf-8")

    def runner(argv: Sequence[str]) -> ProcessResult:
        nonlocal probe_count
        calls.append(list(argv))
        if argv[0] == "/bin/launchctl" and argv[1] == "print":
            body = b"state = running\n\tpid = 777\n" if has_pid else b"state = waiting\n"
            return _proc(argv, code=0, stdout=body)
        if argv[0] == "/bin/launchctl":
            return _proc(argv, code=0)
        if "display-message" in argv:
            probe_count += 1
            # Initial probe fails; second probe after anchor kick succeeds (empty tmux -D).
            return _proc(argv, code=0, stdout=b"888\n") if probe_count >= 3 else _proc(argv, code=1)
        if "list-sessions" in argv:
            return _proc(argv, code=1, stderr=b"no sessions")
        raise AssertionError(f"unexpected command: {argv}")

    result = ensure_tmux_server(
        "claude",
        config_path=conf,
        runner=runner,
        create_session="code",
        anchor_label="org.macos-platform.tmux",
        uid=501,
        sleep_fn=sleeps.append,
        anchor_wait_polls=5,
        anchor_wait_interval_s=0.1,
    )
    assert result["running"] is True
    assert result["created"] is False
    assert result["anchor_loaded"] is True
    assert ["/bin/launchctl", "print", "gui/501/org.macos-platform.tmux"] in calls
    assert ["/bin/launchctl", *expected_signal, "gui/501/org.macos-platform.tmux"] in calls
    assert sleeps == [0.1]
    assert all("new-session" not in cmd for cmd in calls)


def test_ensure_tmux_server_never_falls_back_to_new_session_when_anchor_loaded_but_slow(tmp_path: Path) -> None:
    """S-46/D-20: if the dedicated anchor job is loaded and does not answer in time, exit unready without hijacking."""
    calls: list[list[str]] = []
    sleeps: list[float] = []
    conf = tmp_path / "tmux.conf"
    conf.write_text("set -g status on\n", encoding="utf-8")

    def runner(argv: Sequence[str]) -> ProcessResult:
        calls.append(list(argv))
        if argv[0] == "/bin/launchctl" and argv[1] == "print":
            return _proc(argv, code=0, stdout=b"state = waiting\n")
        if argv[0] == "/bin/launchctl":
            return _proc(argv, code=0)
        return _proc(argv, code=1)

    result = ensure_tmux_server(
        "claude",
        config_path=conf,
        runner=runner,
        create_session="code",
        anchor_label="org.macos-platform.tmux",
        uid=501,
        sleep_fn=sleeps.append,
        anchor_wait_polls=2,
        anchor_wait_interval_s=0.05,
    )
    assert result["running"] is False
    assert result["created"] is False
    assert result["anchor_loaded"] is True
    assert len(sleeps) == 2
    assert all("new-session" not in cmd for cmd in calls)


def test_ensure_tmux_server_unloaded_anchor_creates_menu_launcher_session(tmp_path: Path) -> None:
    """S-46/D-20: when org.macos-platform.tmux is not loaded, create code with MP_PYTHON and -n menu claude-select --launcher."""
    calls: list[list[str]] = []
    conf = tmp_path / "tmux.conf"
    conf.write_text("set -g status on\n", encoding="utf-8")

    def runner(argv: Sequence[str]) -> ProcessResult:
        calls.append(list(argv))
        if argv[0] == "/bin/launchctl" and argv[1] == "print":
            return _proc(argv, code=113, stderr=b"Could not find service")
        if "display-message" in argv:
            return _proc(argv, code=1)
        if "new-session" in argv:
            return _proc(argv, code=0)
        raise AssertionError(f"unexpected command: {argv}")

    result = ensure_tmux_server(
        "claude",
        config_path=conf,
        runner=runner,
        create_session="code",
        uid=501,
    )
    assert result["running"] is True
    assert result["created"] is True
    assert result["anchor_loaded"] is False
    assert ["/bin/launchctl", "print", "gui/501/org.macos-platform.tmux"] in calls
    create_cmd = calls[-1]
    assert create_cmd[:9] == [DEFAULT_TMUX_BIN, "-L", "claude", "-f", str(conf), "new-session", "-d", "-s", "code"]
    assert "-e" in create_cmd and any(part.startswith("MP_PYTHON=") for part in create_cmd)
    menu_idx = create_cmd.index("-n")
    assert create_cmd[menu_idx + 1] == "menu"
    assert str(tmux_server.launcher_script_path()) in create_cmd[menu_idx + 2]
    assert create_cmd[menu_idx + 2].endswith("--launcher")


def test_a_claude_socket_in_a_private_folder_never_signals_the_live_job(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TMUX_TMPDIR", raising=False)
    assert tmux_server._effective_anchor_label("claude", None) == tmux_server.DEFAULT_ANCHOR_LABEL
    monkeypatch.setenv("TMUX_TMPDIR", "/tmp/private")
    assert tmux_server._effective_anchor_label("claude", None) is None
    assert tmux_server._effective_anchor_label("mp-test-1", None) is None
