"""``macctl ios-voice`` dispatcher: legacy verbs reach the iOS build script; dry runs never touch devices."""

from __future__ import annotations

import io
from pathlib import Path
import shutil
from typing import Any

import pytest

from mpcore.process import ProcessResult
from mpvoice.commands import default_ios_dir, macctl_command, parse_ios_voice_argv


class _Recorder:
    def __init__(self, code: int = 0) -> None:
        self.calls: list[dict[str, Any]] = []
        self.code = code

    def __call__(self, argv, *, timeout, max_output_bytes, env, cwd):
        self.calls.append({"argv": list(argv), "env": dict(env), "cwd": cwd})
        return ProcessResult(argv=list(argv), returncode=self.code, stdout=b"ok\n", stderr=b"", timed_out=False,
                             duration_ms=1)


def _ios_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "ios"
    directory.mkdir()
    (directory / "build-ios-voice.sh").write_text("#!/bin/bash\n")
    return directory


@pytest.mark.parametrize(("argv", "verb"), [
    ([], "doctor"), (["status"], "doctor"), (["build", "--team", "T"], "build"), (["install", "--device", "D"], "install"),
    (["open"], "open"), (["xcodegen"], "xcodegen"), (["configure"], "configure"), (["--help"], "help"),
])
def test_verbs_map_onto_the_build_script(tmp_path: Path, argv: list[str], verb: str) -> None:
    runner = _Recorder()
    out = io.StringIO()
    code = macctl_command(None, "ios-voice", ["--ios-dir", str(_ios_dir(tmp_path)), *argv], runner=runner, env={},
                          out=out, err=io.StringIO())
    assert code == 0 and out.getvalue() == "ok\n"
    call = runner.calls[0]
    assert call["argv"][:3] == ["/bin/bash", str(tmp_path / "ios" / "build-ios-voice.sh"), verb]
    assert call["argv"][3:] == argv[1:]
    assert "VOICE_DRY_RUN" not in call["env"]


def test_dry_run_is_forwarded_and_exit_codes_propagate(tmp_path: Path) -> None:
    runner = _Recorder(code=7)
    code = macctl_command(None, "ios-voice", ["install", "--dry-run", "--device", "UDID"], runner=runner,
                          env={"MP_IOS_PROJECT_DIR": str(_ios_dir(tmp_path))}, out=io.StringIO(), err=io.StringIO())
    assert code == 7
    assert runner.calls[0]["env"]["VOICE_DRY_RUN"] == "1"
    assert runner.calls[0]["argv"][2:] == ["install", "--device", "UDID"]


def test_usage_errors_never_run_anything(tmp_path: Path) -> None:
    runner = _Recorder()
    err = io.StringIO()
    assert macctl_command(None, "ios-voice", ["deploy"], runner=runner, env={}, out=io.StringIO(), err=err) == 2
    assert "unknown subcommand" in err.getvalue()
    assert macctl_command(None, "ios-voice", ["--ios-dir"], runner=runner, env={}, out=io.StringIO(), err=err) == 2
    missing = macctl_command(None, "ios-voice", ["--ios-dir", str(tmp_path / "none")], runner=runner, env={},
                             out=io.StringIO(), err=err)
    assert missing == 1 and not runner.calls
    with pytest.raises(ValueError):
        parse_ios_voice_argv(["bogus"])


@pytest.mark.skipif(shutil.which("plutil") is None, reason="needs macOS plutil")
def test_doctor_runs_the_real_script_read_only() -> None:
    out, err = io.StringIO(), io.StringIO()
    code = macctl_command(None, "ios-voice", ["status"], out=out, err=err)
    assert code == 0, err.getvalue()
    assert "UIBackgroundModes = audio" in out.getvalue()
    assert (default_ios_dir() / "App" / "Info.plist").is_file()


@pytest.mark.skipif(shutil.which("plutil") is None, reason="needs macOS plutil")
def test_install_dry_run_prints_device_commands_without_running_them() -> None:
    import os

    env = {**os.environ, "VOICE_DEVELOPMENT_TEAM": "ABCDE12345"}
    out, err = io.StringIO(), io.StringIO()
    code = macctl_command(None, "ios-voice", ["install", "--dry-run", "--device", "00008110-TEST"], env=env,
                          out=out, err=err)
    assert code == 0, err.getvalue()
    lines = [line for line in out.getvalue().splitlines() if line.startswith("+ ")]
    assert any("xcodebuild" in line and line.endswith(" build") for line in lines)
    assert any("devicectl device install app --device 00008110-TEST" in line for line in lines)
    # Negative control: install without a signing team refuses before printing any device command.
    unsigned = {k: v for k, v in os.environ.items() if k != "VOICE_DEVELOPMENT_TEAM"}
    out2 = io.StringIO()
    assert macctl_command(None, "ios-voice", ["install", "--dry-run", "--device", "X"], env=unsigned, out=out2,
                          err=io.StringIO()) != 0
    assert "devicectl" not in out2.getvalue()


def test_default_ios_dir_prefers_mactrl_source_dir_and_guards_non_editable_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-25: Non-editable wheel installs check MACTRL_SOURCE_DIR first and raise a clear error instead of pointing into site-packages."""
    import mpvoice.commands as voice_commands

    source_root = tmp_path / "src-monorepo"
    ios_pkg = source_root / "packages" / "ios"
    ios_pkg.mkdir(parents=True)
    (ios_pkg / "build-ios-voice.sh").write_text("#!/bin/bash\n")

    # Simulate non-editable install under site-packages/mpvoice/commands.py
    fake_site_file = tmp_path / "venv" / "lib" / "python3.13" / "site-packages" / "mpvoice" / "commands.py"
    fake_site_file.parent.mkdir(parents=True)
    fake_site_file.write_text("# stub\n")
    monkeypatch.setattr(voice_commands, "__file__", str(fake_site_file))

    # 1. With MACTRL_SOURCE_DIR pointing at the monorepo, resolves <source_dir>/packages/ios
    resolved = voice_commands.resolve_ios_dir(None, {"MACTRL_SOURCE_DIR": str(source_root)})
    assert resolved == ios_pkg

    # 2. Without MACTRL_SOURCE_DIR or MP_IOS_PROJECT_DIR, raises clear FileNotFoundError
    with pytest.raises(FileNotFoundError, match=r"MACTRL_SOURCE_DIR"):
        voice_commands.default_ios_dir({})

    # 3. macctl_command turns the error into exit code 1 with a helpful message and never invokes runner
    runner = _Recorder()
    err = io.StringIO()
    code = macctl_command(None, "ios-voice", ["doctor"], runner=runner, env={}, out=io.StringIO(), err=err)
    assert code == 1
    assert not runner.calls
    assert "MACTRL_SOURCE_DIR" in err.getvalue()
    assert "site-packages" not in err.getvalue()

