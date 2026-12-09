"""Subprocess entrypoint tests for `python -m mpcli` using mpcore.process.run_argv."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

from mpcore.process import run_argv

_PLATFORM_ROOT = Path(__file__).resolve().parents[3]
_SRC_PATHS = [
    _PLATFORM_ROOT / "packages" / "core" / "src",
    _PLATFORM_ROOT / "packages" / "cli" / "src",
    _PLATFORM_ROOT / "packages" / "host" / "src",
]


def _isolated_env(home_dir: Path) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home_dir),
        "PYTHONPATH": os.pathsep.join(str(p) for p in _SRC_PATHS),
        "PYTHONNOUSERSITE": "0",
        "TERM": "dumb",
    }
    return env


def test_python_m_mpcli_help_succeeds_in_isolated_subprocess(tmp_path: Path) -> None:
    result = run_argv(
        [sys.executable, "-m", "mpcli", "--help"],
        timeout=15.0,
        cwd=tmp_path,
        env=_isolated_env(tmp_path),
    )
    assert not result.timed_out
    assert result.returncode == 0
    stdout = result.stdout.decode("utf-8", errors="replace")
    for cmd in ("plan", "check", "apply", "status", "doctor"):
        assert cmd in stdout


def test_python_m_mpcli_doctor_validates_profile_and_rejects_icloud_root(tmp_path: Path) -> None:
    good_profile = tmp_path / "good.json"
    good_profile.write_text(
        json.dumps({"state_dir": str(tmp_path / "state"), "cache_dir": str(tmp_path / "cache")}),
        encoding="utf-8",
    )
    good = run_argv(
        [sys.executable, "-m", "mpcli", "doctor", "--profile", str(good_profile), "--json"],
        timeout=15.0,
        cwd=tmp_path,
        env=_isolated_env(tmp_path),
    )
    assert not good.timed_out
    assert good.returncode == 0
    good_payload = json.loads(good.stdout.decode("utf-8"))
    assert good_payload["ok"] is True

    bad_profile = tmp_path / "bad.json"
    bad_profile.write_text(
        json.dumps({"state_dir": "~/Documents/state", "cache_dir": str(tmp_path / "cache")}),
        encoding="utf-8",
    )
    bad = run_argv(
        [sys.executable, "-m", "mpcli", "doctor", "--profile", str(bad_profile), "--json"],
        timeout=15.0,
        cwd=tmp_path,
        env=_isolated_env(tmp_path),
    )
    assert not bad.timed_out
    assert bad.returncode == 1
    bad_payload = json.loads(bad.stdout.decode("utf-8"))
    assert bad_payload["ok"] is False
