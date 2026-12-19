"""Paths and interpreters that mpclaude records for long-lived consumers stay version-agnostic.

Every test builds a throwaway uv-style layout (``.local/share/uv/python/cpython-3.99.x-test``)
under ``tmp_path`` with its own ``.local/bin/python3`` link and ``mactrl`` asset link; nothing
reads or writes the real ``~/.local``, a live tmux server, or a live workspace.
"""

from __future__ import annotations

from collections.abc import Sequence
import json
import os
from pathlib import Path
import shutil
import sys

import pytest

from mpcore.process import ProcessResult
from mpclaude import tmux_server
from mpclaude.paths import PACKAGED_ASSETS, assets_dir
from mpclaude.session_supervisor_attach import entry_starts
from mpclaude.session_supervisor_host import entry_argv

VERSIONED = "cpython-3.99.0-test"
UPGRADED = "cpython-3.99.1-test"


def _result(argv: Sequence[str], rc: int = 0, out: str = "") -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=rc, stdout=out.encode(), stderr=b"", timed_out=False,
                         duration_ms=0.0)


def _asset_link(home: Path) -> tuple[Path, Path]:
    """Versioned site-packages copy of the packaged assets plus the default asset link under ``home``."""
    versioned = home / ".local/share/uv/python" / VERSIONED / "lib/python3.99/site-packages/mpclaude/assets"
    shutil.copytree(PACKAGED_ASSETS, versioned, symlinks=True)
    link = home / ".local/share/mactrl/assets/mpclaude"
    link.parent.mkdir(parents=True)
    link.symlink_to(versioned, target_is_directory=True)
    return versioned, link


def _stub_exec(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


@pytest.fixture
def versioned_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Run as an old versioned uv interpreter while ``~/.local/bin/python3`` already points at a newer one."""
    uv = tmp_path / ".local/share/uv/python"
    old = _stub_exec(uv / VERSIONED / "bin/python3.99")
    new = _stub_exec(uv / UPGRADED / "bin/python3.99")
    link = tmp_path / ".local/bin/python3"
    link.parent.mkdir(parents=True)
    link.symlink_to(new)
    monkeypatch.setattr(sys, "executable", str(old))
    monkeypatch.delenv("MP_PYTHON", raising=False)
    return link, old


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
    (versioned / "tmux.conf").unlink()
    assert assets_dir(env) == PACKAGED_ASSETS
    shutil.rmtree(versioned)
    assert link.is_symlink() and not link.exists()
    assert assets_dir(env) == PACKAGED_ASSETS


def test_tmux_server_paths_and_defaults_follow_the_asset_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _, link = _asset_link(tmp_path)
    fake_select = _stub_exec(tmp_path / "bin" / "claude-select")
    monkeypatch.setenv("MACTRL_ASSETS_DIR", str(link.parent))
    monkeypatch.setenv("CLAUDE_SELECT_BIN", str(fake_select))
    assert tmux_server.main_config_path() == link / "tmux.conf"
    assert tmux_server.native_selection_config_path() == link / "tmux-native-selection.conf"
    assert tmux_server.launcher_script_path() == fake_select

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
    assert create[-1] == f"{fake_select} --launcher"
    assert not any(VERSIONED in part for part in create)


# ── Recorded interpreter ─────────────────────────────────────────────────────


def test_recorded_mp_python_is_the_stable_link_unless_configured(
    tmp_path: Path, versioned_python: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    python_link, old = versioned_python
    assert tmux_server._default_mp_python() == str(python_link)
    assert tmux_server._clean_foreground_env()["MP_PYTHON"] == str(python_link)
    assert entry_argv({"PATH": str(tmp_path / "no-bin")}) == [str(python_link), "-m", "mpclaude.session_supervisor"]

    monkeypatch.setenv("MP_PYTHON", "/opt/custom/python3")
    assert tmux_server._default_mp_python() == "/opt/custom/python3"

    # Negative control: without the stable link the versioned interpreter is all there is.
    python_link.unlink()
    monkeypatch.delenv("MP_PYTHON")
    assert tmux_server._default_mp_python() == str(old)


def test_entry_starts_check(tmp_path: Path) -> None:
    good = tmp_path / "good"
    good.write_text('#!/bin/sh\n[ "$1" = --help ] || exit 9\n')
    good.chmod(0o755)
    broken = tmp_path / "broken"
    broken.write_text("#!/bin/sh\nexit 1\n")
    broken.chmod(0o755)
    assert entry_starts([str(good)])
    assert not entry_starts([str(broken)])
    assert not entry_starts([str(tmp_path / "missing")])
