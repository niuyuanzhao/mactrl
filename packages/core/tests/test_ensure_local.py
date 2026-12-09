"""Tests for iCloud dataless file materialization (`mpcore.fs.ensure_local`) and SnapshotLoader wiring."""

from __future__ import annotations

import errno
from pathlib import Path

import pytest

from mpcore.fs import PassiveStat, SF_DATALESS, ensure_local
from mpcore.process import ProcessResult
from mpcore.resource import ResourceSpec, SnapshotLoader


def _ok(argv: list[str]) -> ProcessResult:
    return ProcessResult(argv=tuple(argv), returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=1)


def test_ensure_local_noop_for_local_file(tmp_path: Path) -> None:
    target = tmp_path / "local.yaml"
    target.write_text("ok: true\n", encoding="utf-8")
    calls: list[list[str]] = []
    hydrated = ensure_local(target, runner=lambda argv: calls.append(list(argv)) or _ok(list(argv)))
    assert hydrated is False
    assert calls == []


def test_ensure_local_hydrates_dataless_placeholder(tmp_path: Path) -> None:
    target = tmp_path / "cloud.yaml"
    states = iter([
        PassiveStat(status="dataless", size=12, mtime_ns=1, ino=1, is_dir=False, flags=SF_DATALESS),
        PassiveStat(status="dataless", size=12, mtime_ns=1, ino=1, is_dir=False, flags=SF_DATALESS),
        PassiveStat(status="ok", size=12, mtime_ns=2, ino=1, is_dir=False, flags=0),
    ])
    calls: list[list[str]] = []
    sleeps: list[float] = []
    now = [0.0]

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt

    hydrated = ensure_local(
        target,
        timeout=5.0,
        poll_interval=0.1,
        runner=lambda argv: calls.append(list(argv)) or _ok(list(argv)),
        probe=lambda _: next(states),
        clock=fake_clock,
        sleep=fake_sleep,
    )
    assert hydrated is True
    assert calls == [["/usr/bin/brctl", "download", str(target)]]
    assert sleeps == [0.1]


def test_ensure_local_raises_edeadlk_on_timeout(tmp_path: Path) -> None:
    target = tmp_path / "stuck.yaml"
    now = [0.0]

    def fake_sleep(dt: float) -> None:
        now[0] += dt

    with pytest.raises(OSError) as excinfo:
        ensure_local(
            target,
            timeout=0.3,
            poll_interval=0.2,
            runner=lambda argv: _ok(list(argv)),
            probe=lambda _: PassiveStat(status="dataless", size=10, mtime_ns=1, ino=1, is_dir=False, flags=SF_DATALESS),
            clock=lambda: now[0],
            sleep=fake_sleep,
        )
    assert excinfo.value.errno == errno.EDEADLK


def test_snapshot_loader_invokes_ensure_local_before_reading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "cfg.json"
    target.write_text('{"a": 1}\n', encoding="utf-8")
    seen: list[Path] = []
    monkeypatch.setattr("mpcore.resource.ensure_local", lambda p: seen.append(Path(p)) or False)
    rev = SnapshotLoader(ResourceSpec(path=target, codec="json")).load()
    assert rev.value == {"a": 1}
    assert seen == [target]


def test_ensure_local_follows_symlink_and_hydrates_dataless_target(tmp_path: Path) -> None:
    real_target = tmp_path / "icloud_target.yaml"
    real_target.write_text("k: v\n", encoding="utf-8")
    link_path = tmp_path / "linked.yaml"
    link_path.symlink_to(real_target)
    resolved_target = real_target.resolve()

    target_states = iter([
        PassiveStat(status="dataless", size=12, mtime_ns=1, ino=2, is_dir=False, flags=SF_DATALESS),
        PassiveStat(status="ok", size=12, mtime_ns=2, ino=2, is_dir=False, flags=0),
    ])
    calls: list[list[str]] = []

    def fake_probe(p: Path | str) -> PassiveStat:
        if Path(p) == link_path:
            return PassiveStat(status="symlink", size=10, mtime_ns=1, ino=1, is_dir=False, flags=0)
        assert Path(p) == resolved_target
        return next(target_states)

    hydrated = ensure_local(
        link_path,
        timeout=5.0,
        poll_interval=0.01,
        runner=lambda argv: calls.append(list(argv)) or _ok(list(argv)),
        probe=fake_probe,
        clock=lambda: 0.0,
        sleep=lambda _dt: None,
    )
    assert hydrated is True
    assert calls == [["/usr/bin/brctl", "download", str(resolved_target)]]

