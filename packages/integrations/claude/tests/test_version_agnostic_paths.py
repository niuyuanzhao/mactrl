"""Paths and interpreters that mpclaude records for long-lived consumers stay version-agnostic.

Every test builds a throwaway uv-style layout (``.local/share/uv/python/cpython-3.99.x-test``)
under ``tmp_path`` with its own ``.local/bin/python3`` link and ``mactrl`` asset link; nothing
reads or writes the real ``~/.local``, a live tmux server, or a live workspace. Watcher re-exec is
exercised with injected exec, clock, and self-check callables.
"""

from __future__ import annotations

from collections.abc import Sequence
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from mpcore.process import ProcessResult
from mpclaude import select_cli, select_model, select_ops, select_picker, select_watch, tmux_server, web_shell
from mpclaude.paths import PACKAGED_ASSETS, assets_dir
from mpclaude.select_model import SelectContext
from mpclaude.select_watch import InterpreterFollow, run_watch
from mpclaude.session_supervisor_attach import entry_starts
from mpclaude.session_supervisor_host import entry_argv

VERSIONED = "cpython-3.99.0-test"
UPGRADED = "cpython-3.99.1-test"


def _result(argv: Sequence[str], rc: int = 0, out: str = "") -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=rc, stdout=out.encode(), stderr=b"", timed_out=False,
                         duration_ms=0.0)


class Recorder:
    """tmux runner stub: has-session fails, new-window prints a window index, everything else succeeds."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str]) -> ProcessResult:
        self.calls.append(list(argv))
        if "has-session" in argv:
            return _result(argv, 1)
        if "new-window" in argv:
            return _result(argv, 0, "3\n")
        return _result(argv)

    def command(self, name: str) -> list[str]:
        return next(call for call in self.calls if name in call)


def _asset_link(home: Path) -> tuple[Path, Path]:
    """Versioned site-packages copy of the packaged assets plus the default asset link under ``home``."""
    versioned = home / ".local/share/uv/python" / VERSIONED / "lib/python3.99/site-packages/mpclaude/assets"
    shutil.copytree(PACKAGED_ASSETS, versioned, symlinks=True)
    link = home / ".local/share/mactrl/assets/mpclaude"
    link.parent.mkdir(parents=True)
    link.symlink_to(versioned, target_is_directory=True)
    return versioned, link


def _stub_python(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


@pytest.fixture
def versioned_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Run as an old versioned uv interpreter while ``~/.local/bin/python3`` already points at a newer one."""
    uv = tmp_path / ".local/share/uv/python"
    old = _stub_python(uv / VERSIONED / "bin/python3.99")
    new = _stub_python(uv / UPGRADED / "bin/python3.99")
    link = tmp_path / ".local/bin/python3"
    link.parent.mkdir(parents=True)
    link.symlink_to(new)
    monkeypatch.setattr(sys, "executable", str(old))
    monkeypatch.delenv("MP_PYTHON", raising=False)
    return link, old


def _select_env(home: Path, **extra: str) -> dict[str, str]:
    env = {"HOME": str(home), "XDG_CONFIG_HOME": str(home / "cfg"), "CLAUDE_SELECT_TMUX_BIN": "/usr/bin/false",
           "CLAUDE_SELECT_TMUX_SOCK": "mp-test-fake", "CLAUDE_CONFIG_DIR": str(home / "claude"),
           "PATH": os.environ.get("PATH", "")}
    env.update(extra)
    return env


# ── Asset directory resolution ───────────────────────────────────────────────


def test_assets_dir_prefers_a_complete_link_and_falls_back_to_the_packaged_assets(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path)}
    assert assets_dir(env) == PACKAGED_ASSETS
    versioned, link = _asset_link(tmp_path)
    assert assets_dir(env) == link
    assert assets_dir({"HOME": "/nonexistent", "MACTRL_ASSETS_DIR": str(link.parent)}) == link

    # The link is authoritative even when it points at another package version than the running code.
    (versioned / "tmux.conf").write_text("# another release\n")
    assert assets_dir(env) == link

    # Negative controls: an incomplete or dangling link is never used.
    (versioned / "claude-select").unlink()
    assert assets_dir(env) == PACKAGED_ASSETS
    shutil.rmtree(versioned)
    assert link.is_symlink() and not link.exists()
    assert assets_dir(env) == PACKAGED_ASSETS


def test_tmux_server_paths_and_defaults_follow_the_asset_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _, link = _asset_link(tmp_path)
    monkeypatch.setenv("MACTRL_ASSETS_DIR", str(link.parent))
    assert tmux_server.main_config_path() == link / "tmux.conf"
    assert tmux_server.native_selection_config_path() == link / "tmux-native-selection.conf"
    assert tmux_server.launcher_script_path() == link / "claude-select"

    assert tmux_server.main(["--socket", "mp-test-va", "--dry-run", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["config"] == str(link / "tmux.conf")

    calls: list[list[str]] = []

    def runner(argv: Sequence[str]) -> ProcessResult:
        calls.append(list(argv))
        return _result(argv, 1 if "display-message" in argv else 0)

    assert tmux_server.main(["--socket", "mp-test-va", "--ensure-only", "--create-session", "code"],
                            runner=runner) == 0
    create = calls[-1]
    assert create[3:5] == ["-f", str(link / "tmux.conf")]
    assert create[-1] == f"{link / 'claude-select'} --launcher"
    assert not any(VERSIONED in part for part in create)


def test_select_context_and_spawned_pane_commands_carry_no_versioned_path(
    tmp_path: Path, versioned_python: tuple[Path, Path],
) -> None:
    python_link, _ = versioned_python
    _, link = _asset_link(tmp_path)
    runner = Recorder()
    env = _select_env(tmp_path)
    ctx = SelectContext.from_env(env, runner=runner)
    assert ctx.self_argv == (str(link / "claude-select"),)
    assert ctx.tmux_conf == link / "tmux.conf"
    assert ctx.tools_file == link / "claude-select-tools.txt"
    assert ctx.spawn_env_args() == ["-e", f"MP_PYTHON={python_link}"]

    assert web_shell.ensure_shell_session(ctx, env)
    shell = runner.command("new-session")
    wrapper = shell.index(web_shell._SHELL_WRAPPER)
    assert shell[wrapper + 4:] == [str(link / "claude-select")]
    assert f"MP_PYTHON={python_link}" in shell and str(link / "tmux.conf") in shell

    work = tmp_path / "work"
    work.mkdir()
    assert select_ops.open_new(ctx, str(work))
    window = runner.command("new-window")
    assert window[window.index("--") + 1:] == [str(link / "claude-select"), "--enter", str(work), "new"]

    for call in runner.calls:
        assert not any("cpython-" in part for part in call), call

    # Negative control: without the asset link the same commands name the packaged directory.
    shutil.rmtree(tmp_path / ".local/share/mactrl")
    assert SelectContext.from_env(env, runner=Recorder()).self_argv == (str(PACKAGED_ASSETS / "claude-select"),)


# ── Recorded interpreter ─────────────────────────────────────────────────────


def test_recorded_mp_python_is_the_stable_link_unless_configured(
    tmp_path: Path, versioned_python: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    python_link, old = versioned_python
    env = _select_env(tmp_path)
    assert select_cli.main(["--help"], env=env) == 0
    assert env["MP_PYTHON"] == str(python_link)
    configured = _select_env(tmp_path, MP_PYTHON="/opt/custom/python3")
    assert select_cli.main(["--help"], env=configured) == 0
    assert configured["MP_PYTHON"] == "/opt/custom/python3"
    capsys.readouterr()

    ctx = SelectContext.from_env(_select_env(tmp_path, CLAUDE_SELECT_SELF="/opt/fake/claude-select"),
                                 runner=Recorder())
    state = tmp_path / "pick"
    state.mkdir()
    assert select_picker._pick_env(ctx, state, "")["MP_PYTHON"] == str(python_link)
    assert tmux_server._default_mp_python() == str(python_link)
    assert tmux_server._clean_foreground_env()["MP_PYTHON"] == str(python_link)
    assert entry_argv({"PATH": str(tmp_path / "no-bin")}) == [str(python_link), "-m", "mpclaude.session_supervisor"]
    monkeypatch.setattr(select_model, "assets_dir", lambda env=None: tmp_path / "no-assets")
    assert select_model._resolve_self_argv({}) == (str(python_link), "-m", "mpclaude")

    monkeypatch.setenv("MP_PYTHON", "/opt/custom/python3")
    assert ctx.spawn_env_args() == ["-e", "MP_PYTHON=/opt/custom/python3"]
    assert select_picker._pick_env(ctx, state, "")["MP_PYTHON"] == "/opt/custom/python3"
    assert tmux_server._default_mp_python() == "/opt/custom/python3"

    # Negative control: without the stable link the versioned interpreter is all there is.
    python_link.unlink()
    monkeypatch.delenv("MP_PYTHON")
    fallback = _select_env(tmp_path)
    assert select_cli.main(["--help"], env=fallback) == 0
    assert fallback["MP_PYTHON"] == str(old)
    capsys.readouterr()


# ── Watcher interpreter follow-up ────────────────────────────────────────────


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_interpreter_follow_reexecs_only_after_a_switch_and_a_successful_start() -> None:
    clock, target, starts_ok = Clock(), ["/uv/old/bin/python"], [False]
    checks: list[list[str]] = []
    execs: list[tuple[str, list[str]]] = []
    follow = InterpreterFollow(
        loaded="/uv/old/bin/python", target=lambda: target[0],
        starts=lambda argv: checks.append(list(argv)) or starts_ok[0],
        execv=lambda path, argv: execs.append((path, argv)), clock=clock, every=60.0,
    )
    entry, args = ["/assets/mpclaude/claude-select"], ("--watch", "4242")
    follow.poll(entry, args)                # first poll only schedules the check
    target[0] = "/uv/new/bin/python"
    clock.now = 30.0
    follow.poll(entry, args)                # rate limit: no check before a minute passed
    assert checks == [] and execs == []
    clock.now = 60.0
    starts_ok[0] = False
    follow.poll(entry, args)                # half-written install: the new command does not start
    assert checks == [entry] and execs == []
    starts_ok[0] = True
    clock.now = 90.0
    follow.poll(entry, args)
    assert checks == [entry] and execs == []
    clock.now = 120.0
    follow.poll(entry, args)
    assert checks == [entry, entry]
    assert execs == [(entry[0], [*entry, "--watch", "4242"])]

    # No switch, no check: the running interpreter is already the stable one.
    same = InterpreterFollow(loaded="/uv/new/bin/python", target=lambda: "/uv/new/bin/python",
                             starts=lambda argv: pytest.fail("checked without a switch"),
                             execv=lambda path, argv: pytest.fail("re-executed without a switch"),
                             clock=clock, every=60.0)
    same.poll(entry, args)
    clock.now += 600.0
    same.poll(entry, args)


def test_interpreter_follow_refuses_a_target_it_could_not_reach(capsys: pytest.CaptureFixture[str]) -> None:
    clock = Clock()
    checks: list[list[str]] = []

    def failing_exec(path: str, argv: list[str]) -> None:
        raise PermissionError(13, "denied", path)

    follow = InterpreterFollow(loaded="/uv/old", target=lambda: "/uv/new", starts=lambda argv: checks.append(argv) or True,
                               execv=failing_exec, clock=clock, every=60.0)
    entry, args = ["/x/claude-select"], ("--watch", "1")
    follow.poll(entry, args)
    clock.now = 60.0
    follow.poll(entry, args)
    assert follow.refused == "/uv/new" and len(checks) == 1
    clock.now = 120.0
    follow.poll(entry, args)
    assert len(checks) == 1
    assert "/uv/new" in capsys.readouterr().err

    # A re-executed image still running the old interpreter (the launcher picked another one) stops trying.
    missed = InterpreterFollow(loaded="/uv/old", target=lambda: "/uv/new", starts=lambda argv: True,
                               execv=lambda path, argv: pytest.fail("re-executed into a refused target"),
                               clock=clock, every=60.0)
    missed.resumed()
    assert missed.refused == "/uv/new"
    clock.now = 600.0
    missed.poll(entry, args)
    clock.now = 1200.0
    missed.poll(entry, args)
    reached = InterpreterFollow(loaded="/uv/new", target=lambda: "/uv/new")
    reached.resumed()
    assert reached.refused == ""


def test_run_watch_reexecs_while_holding_its_lock_and_the_new_image_reclaims_it(tmp_path: Path) -> None:
    ctx = SelectContext.from_env(_select_env(tmp_path, CLAUDE_SELECT_SELF="/opt/fake/claude-select"),
                                 runner=Recorder())
    sleeper = subprocess.Popen(["/bin/sleep", "30"])
    try:
        spid = str(sleeper.pid)
        lockdir = select_watch.watch_lockdir(tmp_path, spid, ctx.tmux.socket_name, None)
        clock = Clock()
        seen: list[tuple[list[str], str]] = []

        class Replaced(BaseException):
            """Stands in for os.execv, which never returns."""

        def fake_exec(path: str, argv: list[str]) -> None:
            seen.append((argv, (lockdir / "pid").read_text().strip()))
            raise Replaced

        def tick() -> None:
            clock.now += 30.0

        follow = InterpreterFollow(loaded="/uv/old", target=lambda: "/uv/new", starts=lambda argv: True,
                                   execv=fake_exec, clock=clock, every=60.0)
        with pytest.raises(Replaced):
            run_watch(ctx, spid, root=tmp_path, tick=tick, sleep=lambda s: None, interval=0, follow=follow)
        assert seen == [(["/opt/fake/claude-select", "--watch", spid], str(os.getpid()))]

        # The new image runs under the same PID while the old image's lock is still on disk.
        lockdir.mkdir(exist_ok=True)
        (lockdir / "pid").write_text(f"{os.getpid()}\n")
        ticks: list[int] = []

        def new_tick() -> None:
            ticks.append(1)
            sleeper.terminate()
            sleeper.wait(timeout=5)

        reached = InterpreterFollow(loaded="/uv/new", target=lambda: "/uv/new", clock=clock, every=60.0)
        assert run_watch(ctx, spid, root=tmp_path, tick=new_tick, sleep=lambda s: None, interval=0,
                         follow=reached) == 0
        assert ticks == [1] and reached.refused == "" and not lockdir.exists()
    finally:
        if sleeper.poll() is None:
            sleeper.kill()
            sleeper.wait(timeout=5)


def test_run_watch_still_defers_to_a_live_watcher_with_another_pid(tmp_path: Path) -> None:
    ctx = SelectContext.from_env(_select_env(tmp_path), runner=Recorder())
    sleeper = subprocess.Popen(["/bin/sleep", "30"])
    try:
        lockdir = select_watch.watch_lockdir(tmp_path, str(sleeper.pid), ctx.tmux.socket_name, None)
        lockdir.mkdir()
        (lockdir / "pid").write_text(f"{sleeper.pid}\n")
        assert run_watch(ctx, str(sleeper.pid), root=tmp_path, tick=lambda: pytest.fail("second watcher ticked"),
                         sleep=lambda s: None, interval=0, follow=InterpreterFollow()) == 0
        assert (lockdir / "pid").read_text().strip() == str(sleeper.pid)
    finally:
        sleeper.kill()
        sleeper.wait(timeout=5)


def test_stable_interpreter_and_the_start_check(tmp_path: Path, versioned_python: tuple[Path, Path]) -> None:
    python_link, old = versioned_python
    assert select_watch.stable_interpreter() == os.path.realpath(python_link)
    assert select_watch.stable_interpreter() != os.path.realpath(old)

    good = tmp_path / "good"
    good.write_text('#!/bin/sh\n[ "$1" = --help ] || exit 9\n')
    good.chmod(0o755)
    broken = tmp_path / "broken"
    broken.write_text("#!/bin/sh\nexit 1\n")
    broken.chmod(0o755)
    assert entry_starts([str(good)]) and select_watch._entry_starts([str(good)])
    assert not entry_starts([str(broken)])
    assert not entry_starts([str(tmp_path / "missing")])
