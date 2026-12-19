"""Isolated tests for mpcore.fs, mpcore.resource, mpcore.credentials, and mpcore.sqlite."""

from __future__ import annotations

import builtins
import errno
import hashlib
import io
import os
import sqlite3
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from mpcore import fs
from mpcore.credentials import CredentialBroker, SecretRef, SecretValue, resolve_secret
from mpcore.fs import (
    SF_DATALESS,
    DigestMismatchError,
    file_lock,
    iter_tail_lines_reverse,
    read_tail_lines,
    resolve_within_root,
    sha256_hex,
    stat_passive,
    write_file_locked,
)
from mpcore.resource import (
    CasConflictError,
    ManifestError,
    OwnedPatch,
    ResourceError,
    ResourceSpec,
    ResourceStore,
    SnapshotLoader,
)
from mpcore.sqlite import CasTable, Migration, SqliteStore


class _SampleConfig(BaseModel):
    enabled: bool
    count: int = 1
    nested: dict[str, Any] = {}


# ---------------------------------------------------------------------------
# mpcore.fs
# ---------------------------------------------------------------------------


def test_resolve_within_root_positive_and_negative_controls(tmp_path: Path) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "sub").mkdir()
    inside_file = root / "sub" / "doc.txt"
    inside_file.write_text("ok", encoding="utf-8")
    outside_file = outside / "secret.txt"
    outside_file.write_text("nope", encoding="utf-8")

    # Positive containment.
    assert resolve_within_root(root, "sub/doc.txt") == inside_file.resolve()
    assert resolve_within_root(root, ".", allow_root_alias=True) == root.resolve()
    assert resolve_within_root(root, "", allow_root_alias=True) == root.resolve()
    assert resolve_within_root(root, "/", allow_root_alias=True) == root.resolve()

    # Negative controls: root alias disabled, traversal, absolute path, NUL, symlink escape.
    for bad in ("", ".", "/", "../outside/secret.txt", str(outside_file), "sub/\x00doc.txt"):
        with pytest.raises(ValueError):
            resolve_within_root(root, bad)

    escape_link = root / "sub" / "escape"
    escape_link.symlink_to(outside_file)
    with pytest.raises(ValueError):
        resolve_within_root(root, "sub/escape")

    escape_dir = root / "dirlink"
    escape_dir.symlink_to(outside)
    with pytest.raises(ValueError):
        resolve_within_root(root, "dirlink/secret.txt")

    # Symlink resolving inside root remains allowed.
    local_link = root / "local_link"
    local_link.symlink_to(inside_file)
    assert resolve_within_root(root, "local_link") == inside_file.resolve()


def test_stat_passive_statuses_and_no_open_on_all_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    regular = tmp_path / "file.txt"
    regular.write_bytes(b"hello")
    subdir = tmp_path / "subdir"
    subdir.mkdir()
    link = tmp_path / "sym"
    link.symlink_to(regular)
    dir_link = tmp_path / "dirsym"
    dir_link.symlink_to(subdir)

    # Block all open paths BEFORE exercising every stat_passive branch.
    def _forbid_open(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("stat_passive must never open files")

    monkeypatch.setattr(builtins, "open", _forbid_open)
    monkeypatch.setattr(io, "open", _forbid_open)
    monkeypatch.setattr(os, "open", _forbid_open)

    missing = stat_passive(tmp_path / "does_not_exist")
    assert missing.status == "missing"
    assert missing.size is None

    ok = stat_passive(regular)
    assert ok.status == "ok"
    assert ok.size == 5
    assert ok.ino == os.lstat(regular).st_ino
    assert not ok.is_dir

    sym = stat_passive(link)
    assert sym.status == "symlink"

    # Trailing slash on directory symlink must still report symlink (not followed as ok).
    trailing_sym = stat_passive(f"{dir_link}/")
    assert trailing_sym.status == "symlink"
    assert stat_passive(f"{dir_link}///").status == "symlink"

    # Root path still works after slash normalization.
    assert stat_passive("/").status == "ok"
    assert stat_passive("/").is_dir is True

    fake_flag_stat = SimpleNamespace(
        st_mode=stat.S_IFREG | 0o644,
        st_size=4096,
        st_blocks=8,
        st_mtime_ns=12345,
        st_ino=77,
        st_flags=SF_DATALESS,
    )
    monkeypatch.setattr(os, "lstat", lambda _p: fake_flag_stat)
    dl_flag = stat_passive(regular)
    assert dl_flag.status == "dataless"
    assert dl_flag.flags == SF_DATALESS

    fake_zero_blocks = SimpleNamespace(
        st_mode=stat.S_IFREG | 0o644,
        st_size=1024,
        st_blocks=0,
        st_mtime_ns=12346,
        st_ino=78,
        st_flags=0,
    )
    monkeypatch.setattr(os, "lstat", lambda _p: fake_zero_blocks)
    dl_blocks = stat_passive(regular)
    assert dl_blocks.status == "dataless"


def test_write_file_locked_atomic_and_bind_mount_inplace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "config.json"
    first = write_file_locked(target, b'{"v":1}\n', mode="atomic", file_mode=0o600)
    assert stat.S_IMODE(os.lstat(target).st_mode) == 0o600
    assert first.mode == "atomic"
    assert first.bytes_written == 8

    # Atomic replacement swaps in a fresh temp file inode and respects expected_digest.
    second = write_file_locked(
        target,
        b'{"v":2}\n',
        mode="atomic",
        file_mode=0o640,
        expected_digest=first.digest,
    )
    assert stat.S_IMODE(os.lstat(target).st_mode) == 0o640
    assert second.ino != first.ino

    # Negative control: stale digest fails closed before mutating file.
    with pytest.raises(DigestMismatchError) as exc_info:
        write_file_locked(target, b'{"v":3}\n', expected_digest=first.digest)
    assert exc_info.value.actual_digest == second.digest
    assert target.read_bytes() == b'{"v":2}\n'

    # Bind-mount in-place preserves exact inode.
    mounted = tmp_path / "mounted.yaml"
    mounted.write_bytes(b"initial: true\n")
    orig_ino = os.lstat(mounted).st_ino
    orig_digest = hashlib.sha256(b"initial: true\n").hexdigest()

    updated = write_file_locked(
        mounted,
        b"initial: false\n",
        mode="bind_mount_inplace",
        expected_digest=orig_digest,
    )
    assert updated.ino == orig_ino
    assert os.lstat(mounted).st_ino == orig_ino
    assert mounted.read_bytes() == b"initial: false\n"

    # Negative control: validator failure prevents any disk mutation.
    def _reject(_raw: bytes) -> None:
        raise ValueError("bad payload")

    with pytest.raises(ValueError, match="bad payload"):
        write_file_locked(mounted, b"broken", mode="bind_mount_inplace", validate=_reject)
    assert mounted.read_bytes() == b"initial: false\n"

    # Negative control: fsync failure during in-place write rolls back prior bytes and preserves inode.
    real_fsync = os.fsync
    fail_once = {"armed": True}

    def _flaky_fsync(fd: int) -> None:
        if fail_once["armed"]:
            fail_once["armed"] = False
            raise OSError("simulated disk error")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _flaky_fsync)
    with pytest.raises(OSError, match="simulated disk error"):
        write_file_locked(mounted, b"corrupted_new_bytes", mode="bind_mount_inplace")
    assert mounted.read_bytes() == b"initial: false\n"
    assert os.lstat(mounted).st_ino == orig_ino


def test_file_lock_and_read_tail_lines_truncation(tmp_path: Path) -> None:
    lock = tmp_path / "state.lock"
    with file_lock(lock):
        assert lock.exists()
        assert stat.S_IMODE(os.lstat(lock).st_mode) == 0o600

    log_path = tmp_path / "events.log"
    lines = [f"line-{idx:03d}-payload" for idx in range(1, 21)]
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Small byte window starts mid-line; incomplete leading fragment must be discarded.
    tail = read_tail_lines(log_path, max_bytes=45, max_lines=10)
    assert tail == ["line-019-payload", "line-020-payload"]
    assert all(item.startswith("line-") for item in tail)

    # Exact line-boundary window keeps the complete boundary line.
    two_lines = ("line-019-payload\nline-020-payload\n").encode("utf-8")
    exact_tail = read_tail_lines(log_path, max_bytes=len(two_lines), max_lines=10)
    assert exact_tail == ["line-019-payload", "line-020-payload"]

    # max_lines cap returns only the tail subset.
    assert read_tail_lines(log_path, max_bytes=4096, max_lines=3) == lines[-3:]

    # Single line longer than max_bytes yields empty list rather than returning a partial fragment.
    long_line = tmp_path / "single.log"
    long_line.write_text("x" * 200, encoding="utf-8")
    assert read_tail_lines(long_line, max_bytes=50, max_lines=5) == []

    # iter_tail_lines_reverse stitches across small chunks, respects line boundaries, and skips oversized lines.
    assert list(iter_tail_lines_reverse(log_path, max_bytes=4096, chunk_bytes=23)) == [
        item.encode("utf-8") for item in reversed(lines)
    ]
    assert list(iter_tail_lines_reverse(log_path, max_bytes=45, chunk_bytes=16)) == [
        b"line-020-payload",
        b"line-019-payload",
    ]
    assert list(iter_tail_lines_reverse(log_path, max_bytes=len(two_lines), chunk_bytes=11)) == [
        b"line-020-payload",
        b"line-019-payload",
    ]
    oversized = tmp_path / "oversized.log"
    oversized.write_bytes(b"first\r\n" + b"Z" * 120 + b"\nlast\n")
    assert list(iter_tail_lines_reverse(oversized, max_bytes=4096, chunk_bytes=17, max_line_bytes=40)) == [
        b"last",
        b"first",
    ]


def test_file_lock_mutual_exclusion_and_symlink_rejection(tmp_path: Path) -> None:
    lock = tmp_path / "mutex.lock"
    events: list[str] = []
    t1_holding = threading.Event()
    t2_attempting = threading.Event()
    t1_release = threading.Event()

    def _holder() -> None:
        with file_lock(lock):
            events.append("t1_acquired")
            t1_holding.set()
            t2_attempting.wait(timeout=5.0)
            time.sleep(0.08)
            events.append("t1_releasing")
            t1_release.set()

    def _waiter() -> None:
        assert t1_holding.wait(timeout=5.0)
        t2_attempting.set()
        with file_lock(lock):
            events.append("t2_acquired")

    th1 = threading.Thread(target=_holder)
    th2 = threading.Thread(target=_waiter)
    th1.start()
    th2.start()
    th1.join(timeout=5.0)
    th2.join(timeout=5.0)
    assert not th1.is_alive() and not th2.is_alive()
    assert t1_release.is_set()
    assert events == ["t1_acquired", "t1_releasing", "t2_acquired"]

    # Planted symlink at lock path must fail closed via O_NOFOLLOW.
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"untouched")
    sym_lock = tmp_path / ".victim.lock"
    sym_lock.symlink_to(victim)
    with pytest.raises(OSError) as exc_info:
        with file_lock(sym_lock):
            pass
    assert exc_info.value.errno == errno.ELOOP
    assert victim.read_bytes() == b"untouched"


def test_file_lock_nonblocking_fails_fast_and_can_be_reacquired(tmp_path: Path) -> None:
    lock = tmp_path / "mutex.lock"
    released = threading.Event()
    ready = threading.Event()

    def holder() -> None:
        with file_lock(lock):
            ready.set()
            released.wait(2)

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert ready.wait(2)
        with pytest.raises(BlockingIOError):
            with file_lock(lock, blocking=False):
                pytest.fail("A second owner entered the held lock.")
    finally:
        released.set()
        thread.join(2)
    assert not thread.is_alive()
    with file_lock(lock, blocking=False):
        assert lock.is_file()


def test_write_file_locked_hardening_modes_symlinks_and_single_fd_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sha256_hex(b"hello") == hashlib.sha256(b"hello").hexdigest()
    with pytest.raises(TypeError):
        sha256_hex("not-bytes")  # type: ignore[arg-type]

    # Strict mode validation.
    with pytest.raises(ValueError, match="Unsupported write mode"):
        write_file_locked(tmp_path / "bad.bin", b"x", mode="invalid_mode")  # type: ignore[arg-type]

    # Dangling symlink fails closed for bind_mount_inplace (never creates target through symlink).
    dangling_target = tmp_path / "would_be_created"
    dangling_link = tmp_path / "dangling.cfg"
    dangling_link.symlink_to(dangling_target)
    with pytest.raises(ValueError, match="symlink"):
        write_file_locked(dangling_link, b"payload", mode="bind_mount_inplace")
    assert not dangling_target.exists()

    # Live symlink also fails closed for bind_mount_inplace.
    live_target = tmp_path / "real.cfg"
    live_target.write_bytes(b"real-data")
    live_link = tmp_path / "live.cfg"
    live_link.symlink_to(live_target)
    with pytest.raises(ValueError, match="symlink"):
        write_file_locked(live_link, b"hijack", mode="bind_mount_inplace")
    assert live_target.read_bytes() == b"real-data"

    # FIFO fails closed for bind_mount_inplace without blocking.
    fifo = tmp_path / "named.fifo"
    os.mkfifo(fifo)
    with pytest.raises(ValueError, match="regular file"):
        write_file_locked(fifo, b"nope", mode="bind_mount_inplace")

    # Single-fd TOCTOU guard: if target path is atomically replaced just before os.open(),
    # bind_mount_inplace reads digest/backup from THAT opened replacement fd, so an expected_digest
    # for the old file raises DigestMismatchError without overwriting the replacement inode with old bytes.
    raced = tmp_path / "raced.yaml"
    raced.write_bytes(b"old-content")
    old_digest = sha256_hex(b"old-content")
    replacement_src = tmp_path / "replacement.tmp"
    replacement_src.write_bytes(b"replacement-content")
    replacement_ino = os.lstat(replacement_src).st_ino

    real_open = os.open
    swapped = {"done": False}

    def _swap_before_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if Path(path) == raced and not swapped["done"]:
            swapped["done"] = True
            os.replace(replacement_src, raced)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", _swap_before_open)
    with pytest.raises(DigestMismatchError) as mismatch:
        write_file_locked(
            raced,
            b"new-attempt",
            mode="bind_mount_inplace",
            expected_digest=old_digest,
        )
    assert swapped["done"] is True
    assert mismatch.value.actual_digest == sha256_hex(b"replacement-content")
    assert os.lstat(raced).st_ino == replacement_ino
    assert raced.read_bytes() == b"replacement-content"

    # Even if fsync fails on the replacement inode, rollback writes back replacement's OWN prior bytes,
    # never old-content from an earlier stat/read!
    monkeypatch.setattr(os, "open", real_open)
    real_fsync = os.fsync
    armed = {"fail": True}

    def _fail_fsync_once(fd: int) -> None:
        if armed["fail"]:
            armed["fail"] = False
            raise OSError("disk full")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _fail_fsync_once)
    with pytest.raises(OSError, match="disk full"):
        write_file_locked(raced, b"partial-new", mode="bind_mount_inplace")
    assert os.lstat(raced).st_ino == replacement_ino
    assert raced.read_bytes() == b"replacement-content"

    # create_exclusive creates once, sets mode, and fails with FileExistsError on collision or dangling symlink.
    monkeypatch.setattr(os, "fsync", real_fsync)
    created_path = tmp_path / "exclusive.bin"
    rec = write_file_locked(created_path, b"first-upload", mode="create_exclusive", file_mode=0o600)
    assert rec.mode == "create_exclusive"
    assert rec.bytes_written == len(b"first-upload")
    assert stat.S_IMODE(os.lstat(created_path).st_mode) == 0o600
    assert created_path.read_bytes() == b"first-upload"

    with pytest.raises(FileExistsError):
        write_file_locked(created_path, b"second-upload", mode="create_exclusive")
    assert created_path.read_bytes() == b"first-upload"

    dangling_excl = tmp_path / "dangling_excl.bin"
    dangling_excl.symlink_to(tmp_path / "absent_excl_target")
    with pytest.raises(FileExistsError):
        write_file_locked(dangling_excl, b"nope", mode="create_exclusive")
    assert not (tmp_path / "absent_excl_target").exists()

    # create_exclusive cleans up partial file on fsync failure.
    fail_excl = tmp_path / "fail_excl.bin"
    armed_excl = {"fail": True}

    def _fail_excl_fsync(fd: int) -> None:
        if armed_excl["fail"]:
            armed_excl["fail"] = False
            raise OSError("exclusive fsync error")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _fail_excl_fsync)
    with pytest.raises(OSError, match="exclusive fsync error"):
        write_file_locked(fail_excl, b"partial", mode="create_exclusive")
    assert not fail_excl.exists()


# ---------------------------------------------------------------------------
# mpcore.resource
# ---------------------------------------------------------------------------


def test_snapshot_loader_stale_stat_retry_and_policies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "settings.json"
    cfg.write_text('{"enabled": true, "count": 2}\n', encoding="utf-8")

    # Simulate stale stat size on first attempt, then stable size on subsequent reads.
    real_stat = os.stat
    stale_calls = {"count": 0}

    def _stale_once(path: Any, *args: Any, **kwargs: Any) -> Any:
        st = real_stat(path, *args, **kwargs)
        if Path(path) == cfg and stale_calls["count"] == 0:
            stale_calls["count"] += 1
            return SimpleNamespace(st_size=st.st_size - 5)
        return st

    monkeypatch.setattr(os, "stat", _stale_once)

    spec_lg = ResourceSpec(
        path=cfg,
        codec="json",
        schema=_SampleConfig,
        reload_policy="last_good",
    )
    loader = SnapshotLoader(spec_lg)
    first = loader.load()
    assert stale_calls["count"] == 1
    assert first.status == "current"
    assert first.value == _SampleConfig(enabled=True, count=2)

    # Corrupt file under reload_policy="last_good" returns degraded cached snapshot.
    cfg.write_text("{broken json", encoding="utf-8")
    degraded = loader.load()
    assert degraded.status == "last_good_degraded"
    assert degraded.value == _SampleConfig(enabled=True, count=2)
    assert degraded.error is not None

    # Required current_required policy fails closed on corrupt or zero-byte manifests.
    strict_loader = SnapshotLoader(
        ResourceSpec(path=cfg, codec="json", schema=_SampleConfig, reload_policy="current_required")
    )
    with pytest.raises(ManifestError):
        strict_loader.load()

    cfg.write_bytes(b"")
    with pytest.raises(ManifestError):
        strict_loader.load()

    # Even with reload_policy="last_good", initial empty/malformed required file fails closed.
    fresh_lg = SnapshotLoader(spec_lg)
    with pytest.raises(ManifestError):
        fresh_lg.load()

    # Optional missing resource returns missing_optional with default_factory value.
    opt_loader = SnapshotLoader(
        ResourceSpec(
            path=tmp_path / "absent.json",
            codec="json",
            schema=_SampleConfig,
            optional=True,
            default_factory=lambda: {"enabled": False, "count": 0},
        )
    )
    opt_rev = opt_loader.load()
    assert opt_rev.status == "missing_optional"
    assert opt_rev.rev == ""
    assert opt_rev.value == _SampleConfig(enabled=False, count=0)


@pytest.mark.parametrize(
    ("codec", "filename", "initial", "patch"),
    [
        ("json", "cfg.json", {"enabled": True, "count": 1, "nested": {"a": 1, "b": 2}}, {"nested": {"b": 9, "c": 3}}),
        ("yaml", "cfg.yaml", {"enabled": True, "count": 1, "nested": {"a": 1, "b": 2}}, {"nested": {"b": 9, "c": 3}}),
        ("toml", "cfg.toml", {"enabled": True, "count": 1, "nested": {"a": 1, "b": 2}}, {"nested": {"b": 9, "c": 3}}),
        ("plist", "cfg.plist", {"enabled": True, "count": 1, "nested": {"a": 1, "b": 2}}, {"nested": {"b": 9, "c": 3}}),
    ],
)
def test_resource_store_codecs_merge_cas_and_post_verify(
    tmp_path: Path,
    codec: Any,
    filename: str,
    initial: dict[str, Any],
    patch: dict[str, Any],
) -> None:
    path = tmp_path / filename
    store = ResourceStore(
        ResourceSpec(
            path=path,
            codec=codec,
            schema=_SampleConfig,
            optional=True,
        )
    )
    rev1 = store.save(initial, expected_rev="")
    assert rev1.status == "current"
    assert rev1.value.nested == {"a": 1, "b": 2}

    # deep_merge updates nested keys while retaining siblings.
    rev2 = store.save(patch, expected_rev=rev1.rev, merge_mode="deep_merge")
    assert rev2.value.nested == {"a": 1, "b": 9, "c": 3}
    assert rev2.value.enabled is True
    assert rev2.rev != rev1.rev

    # Negative control: stale expected_rev raises CasConflictError carrying winning rev and value.
    with pytest.raises(CasConflictError) as conflict:
        store.save({"enabled": False, "count": 99}, expected_rev=rev1.rev)
    assert conflict.value.current_rev == rev2.rev
    assert conflict.value.current_value == rev2.value
    assert store.read().rev == rev2.rev

    # Negative control: post_verify failure rolls back file bytes to rev2.
    observed_in_verify: list[str] = []

    def _fail_verify(written: Any) -> bool:
        observed_in_verify.append(written.rev)
        return False

    with pytest.raises(ResourceError):
        store.save({"enabled": False, "count": 5}, expected_rev=rev2.rev, post_verify=_fail_verify)
    assert len(observed_in_verify) == 1
    assert store.read().rev == rev2.rev
    assert store.read().value == rev2.value


def test_resource_store_text_codec(tmp_path: Path) -> None:
    path = tmp_path / "note.txt"
    store = ResourceStore(ResourceSpec(path=path, codec="text", optional=True))
    rev = store.save("hello world\n", expected_rev="")
    assert rev.value == "hello world\n"
    assert store.read().value == "hello world\n"

    # First save failure on post_verify removes newly created file instead of leaving corrupt bytes.
    fresh_path = tmp_path / "fresh.json"
    fresh_store = ResourceStore(ResourceSpec(path=fresh_path, codec="json", optional=True))

    def _boom(_rev: Any) -> None:
        raise RuntimeError("verify exploded")

    with pytest.raises(RuntimeError, match="verify exploded"):
        fresh_store.save({"enabled": True}, expected_rev="", post_verify=_boom)
    assert not fresh_path.exists()

    # Bind-mount store preserves inode across save and post_verify rollback.
    bm_path = tmp_path / "mounted.json"
    bm_path.write_text('{"enabled": true, "count": 1}\n', encoding="utf-8")
    orig_ino = os.lstat(bm_path).st_ino
    bm_store = ResourceStore(
        ResourceSpec(path=bm_path, codec="json", schema=_SampleConfig, write_mode="bind_mount_inplace")
    )
    bm_rev1 = bm_store.read()
    bm_rev2 = bm_store.save({"enabled": False, "count": 2}, expected_rev=bm_rev1.rev)
    assert os.lstat(bm_path).st_ino == orig_ino
    with pytest.raises(ResourceError):
        bm_store.save({"enabled": True, "count": 3}, expected_rev=bm_rev2.rev, post_verify=lambda _r: False)
    assert os.lstat(bm_path).st_ino == orig_ino
    assert bm_store.read().rev == bm_rev2.rev


def test_owned_patch_preserves_foreign_idempotent_and_clean_remove() -> None:
    patch = OwnedPatch(
        owner="platform-hooks",
        owned_keys={"telemetry": False},
        list_rules={
            "hooks": [
                {"event": "PreToolUse", "command": "/opt/homebrew/bin/guard"},
            ]
        },
    )
    doc = {
        "user_pref": "keep-me",
        "hooks": [
            {"event": "PreToolUse", "command": "/usr/local/bin/user-hook"},
            {"event": "PostToolUse", "command": "/opt/homebrew/bin/stale", "_owner": "platform-hooks"},
            {"event": "PostToolUse", "command": "/opt/homebrew/bin/other", "_owner": "other-owner"},
        ],
    }

    plan1 = patch.inspect(doc)
    assert plan1.changed is True
    assert plan1.added == ("telemetry",)
    assert plan1.updated == ("hooks",)

    merged, applied_plan = patch.apply(doc)
    assert applied_plan == plan1
    assert merged["user_pref"] == "keep-me"
    assert merged["telemetry"] is False
    assert merged["hooks"] == [
        {"event": "PreToolUse", "command": "/usr/local/bin/user-hook"},
        {"event": "PostToolUse", "command": "/opt/homebrew/bin/other", "_owner": "other-owner"},
        {"event": "PreToolUse", "command": "/opt/homebrew/bin/guard", "_owner": "platform-hooks"},
    ]

    # Second pass is an exact no-op.
    merged2, plan2 = patch.apply(merged)
    assert plan2.changed is False
    assert merged2 == merged

    # Clean removal drops only owned keys/entries and leaves foreign entries untouched.
    cleaned, rem_plan = patch.remove(merged)
    assert rem_plan.changed is True
    assert rem_plan.removed == ("telemetry",)
    assert rem_plan.updated == ("hooks",)
    assert cleaned == {
        "user_pref": "keep-me",
        "hooks": [
            {"event": "PreToolUse", "command": "/usr/local/bin/user-hook"},
            {"event": "PostToolUse", "command": "/opt/homebrew/bin/other", "_owner": "other-owner"},
        ],
    }

    # Removing again is a no-op.
    cleaned2, rem_plan2 = patch.remove(cleaned)
    assert rem_plan2.changed is False
    assert cleaned2 == cleaned


def test_snapshot_loader_unstable_reads_never_publish_current_and_redacts_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "unstable.json"
    cfg.write_text('{"enabled": true, "count": 1}\n', encoding="utf-8")

    # Prime last_good with a clean load first.
    lg_loader = SnapshotLoader(
        ResourceSpec(path=cfg, codec="json", schema=_SampleConfig, reload_policy="last_good")
    )
    primed = lg_loader.load()
    assert primed.status == "current"
    assert primed.value == _SampleConfig(enabled=True, count=1)

    # Now make every read observe changing stat mtime_ns so two consecutive (stat, bytes) never match.
    real_stat = os.stat
    tick = {"n": 0}

    def _always_changing_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        st = real_stat(path, *args, **kwargs)
        if Path(path) == cfg:
            tick["n"] += 1
            return SimpleNamespace(
                st_dev=st.st_dev,
                st_ino=st.st_ino,
                st_ctime_ns=st.st_ctime_ns,
                st_mtime_ns=st.st_mtime_ns + tick["n"],
                st_size=st.st_size,
            )
        return st

    monkeypatch.setattr(os, "stat", _always_changing_stat)

    # Under reload_policy="last_good" with existing last_good -> degrades, never "current".
    degraded = lg_loader.load()
    assert degraded.status == "last_good_degraded"
    assert degraded.error is not None
    assert "Unstable snapshot read" in degraded.error
    assert degraded.value == _SampleConfig(enabled=True, count=1)

    # Under current_required (or fresh last_good with no cached good) -> raises ManifestError.
    strict_loader = SnapshotLoader(
        ResourceSpec(path=cfg, codec="json", schema=_SampleConfig, reload_policy="current_required")
    )
    with pytest.raises(ManifestError, match="Unstable snapshot read"):
        strict_loader.load()

    fresh_lg = SnapshotLoader(
        ResourceSpec(path=cfg, codec="json", schema=_SampleConfig, reload_policy="last_good")
    )
    with pytest.raises(ManifestError, match="Unstable snapshot read"):
        fresh_lg.load()

    # Restore os.stat and verify invalid write_mode is rejected strictly.
    monkeypatch.setattr(os, "stat", real_stat)
    with pytest.raises(ValueError, match="Unsupported write_mode"):
        ResourceSpec(path=cfg, codec="json", write_mode="bogus_mode")  # type: ignore[arg-type]

    # Schema validation errors must NOT echo raw input values (e.g. accidental secrets in config).
    secret_payload = "SUPER_SECRET_CONFIG_TOKEN_778899"
    cfg.write_text(f'{{"enabled": true, "count": "{secret_payload}"}}\n', encoding="utf-8")
    with pytest.raises(ManifestError) as val_exc:
        strict_loader.load()
    err_msg = str(val_exc.value)
    assert "count" in err_msg
    assert "int_parsing" in err_msg
    assert secret_payload not in err_msg


# ---------------------------------------------------------------------------
# mpcore.credentials
# ---------------------------------------------------------------------------


def test_secret_value_redaction_and_credential_broker(tmp_path: Path) -> None:
    raw_token = "tok_demo_sensitive_987654"
    secret = SecretValue(raw_token)
    assert str(secret) == "<SecretValue redacted>"
    assert repr(secret) == "<SecretValue redacted>"
    assert f"{secret}" == "<SecretValue redacted>"
    assert f"{secret:>25}".strip() == "<SecretValue redacted>"
    assert raw_token not in str(secret)
    assert raw_token not in repr(secret)
    assert secret.reveal() == raw_token

    # Environment resolution.
    env_ref = SecretRef(name="api", source="env", location="DEMO_API_TOKEN")
    resolved_env = resolve_secret(env_ref, env={"DEMO_API_TOKEN": f"  {raw_token}\n"})
    assert resolved_env is not None
    assert resolved_env.reveal() == raw_token
    assert resolve_secret(env_ref, env={"DEMO_API_TOKEN": "   "}) is None

    # Plain file with 0600 enforcement negative control (0644 rejected).
    plain_file = tmp_path / "plain.secret"
    plain_file.write_text("file_secret_value\n", encoding="utf-8")
    os.chmod(plain_file, 0o644)
    strict_ref = SecretRef(
        name="plain",
        source="plain_file",
        location=str(plain_file),
        require_mode_0600=True,
    )
    broker = CredentialBroker()
    with pytest.raises(PermissionError) as perm_err:
        broker.resolve(strict_ref)
    assert "file_secret_value" not in str(perm_err.value)

    # tighten_mode_0600 accepts non-world-writable legacy files and tightens them on the opened fd,
    # while still failing closed on world-writable files.
    legacy_secret = tmp_path / "legacy_tighten.secret"
    legacy_secret.write_text("legacy_secret_value\n", encoding="utf-8")
    os.chmod(legacy_secret, 0o640)
    tighten_ref = SecretRef(
        name="legacy-tighten",
        source="plain_file",
        location=str(legacy_secret),
        require_mode_0600=True,
        tighten_mode_0600=True,
    )
    resolved_legacy = broker.resolve(tighten_ref)
    assert resolved_legacy is not None and resolved_legacy.reveal() == "legacy_secret_value"
    assert stat.S_IMODE(os.lstat(legacy_secret).st_mode) == 0o600

    world_secret = tmp_path / "world_writable.secret"
    world_secret.write_text("world_secret_value\n", encoding="utf-8")
    os.chmod(world_secret, 0o666)
    with pytest.raises(PermissionError) as world_err:
        broker.resolve(
            SecretRef(
                name="world-tighten",
                source="plain_file",
                location=str(world_secret),
                require_mode_0600=True,
                tighten_mode_0600=True,
            )
        )
    assert "world_secret_value" not in str(world_err.value)

    os.chmod(plain_file, 0o600)
    plain_val = broker.resolve(strict_ref)
    assert plain_val is not None
    assert plain_val.reveal() == "file_secret_value"

    # Dotenv file parsing.
    dotenv_file = tmp_path / "creds.env"
    dotenv_file.write_text('# comment\nAPI_KEY="dotenv_secret_1"\nOTHER=ignored\n', encoding="utf-8")
    os.chmod(dotenv_file, 0o600)
    dotenv_ref = SecretRef(
        name="dotenv",
        source="dotenv_key",
        location=str(dotenv_file),
        key="API_KEY",
        require_mode_0600=True,
        cache_by_mtime=True,
    )
    first_dotenv = broker.resolve(dotenv_ref)
    assert first_dotenv is not None
    assert first_dotenv.reveal() == "dotenv_secret_1"

    # Cached hit returns identical SecretValue; mutating file invalidates cache via mtime/size.
    assert broker.resolve(dotenv_ref) is first_dotenv
    dotenv_file.write_text('API_KEY="dotenv_secret_rotated_2"\n', encoding="utf-8")
    os.chmod(dotenv_file, 0o600)
    rotated = broker.resolve(dotenv_ref)
    assert rotated is not None
    assert rotated.reveal() == "dotenv_secret_rotated_2"

    # JSON nested field resolution and error redaction.
    json_file = tmp_path / "creds.json"
    json_file.write_text('{"provider": {"token": "nested_json_secret"}}\n', encoding="utf-8")
    os.chmod(json_file, 0o600)
    json_ref = SecretRef(
        name="provider",
        source="json_field",
        location=str(json_file),
        key="provider.token",
        require_mode_0600=True,
    )
    json_val = broker.resolve(json_ref)
    assert json_val is not None
    assert json_val.reveal() == "nested_json_secret"

    json_file.write_text('{"provider": "secret_leak_should_not_appear"', encoding="utf-8")
    with pytest.raises(ValueError) as bad_json:
        broker.resolve(json_ref)
    assert "secret_leak_should_not_appear" not in str(bad_json.value)


def test_credential_broker_hardening_symlink_fifo_inode_cache_dotenv_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = CredentialBroker()

    # Symlink target is refused via O_NOFOLLOW.
    real_secret = tmp_path / "real.secret"
    real_secret.write_text("top-secret\n", encoding="utf-8")
    os.chmod(real_secret, 0o600)
    sym_secret = tmp_path / "link.secret"
    sym_secret.symlink_to(real_secret)
    with pytest.raises(ValueError, match="symlink"):
        broker.resolve(
            SecretRef(name="sym", source="plain_file", location=str(sym_secret), require_mode_0600=True)
        )

    # FIFO target is refused immediately via O_NONBLOCK + fstat(S_ISREG) without hanging.
    fifo_secret = tmp_path / "cred.fifo"
    os.mkfifo(fifo_secret)
    os.chmod(fifo_secret, 0o600)
    with pytest.raises(ValueError, match="regular file"):
        broker.resolve(
            SecretRef(name="fifo", source="plain_file", location=str(fifo_secret), require_mode_0600=True)
        )

    # Cache invalidation on same-mtime, same-size inode replacement.
    cred_path = tmp_path / "same_meta.secret"
    cred_path.write_bytes(b"secret_AAA\n")
    os.chmod(cred_path, 0o600)
    fixed_ns = 1_700_000_000_000_000_000
    os.utime(cred_path, ns=(fixed_ns, fixed_ns))
    orig_st = os.stat(cred_path)

    cached_ref = SecretRef(
        name="same_meta",
        source="plain_file",
        location=str(cred_path),
        require_mode_0600=True,
        cache_by_mtime=True,
    )
    first = broker.resolve(cached_ref)
    assert first is not None and first.reveal() == "secret_AAA"
    assert broker.resolve(cached_ref) is first

    # Replace atomically with a brand-new inode that has identical byte size and identical mtime_ns.
    replacement = tmp_path / "same_meta.new"
    replacement.write_bytes(b"secret_BBB\n")
    os.chmod(replacement, 0o600)
    os.utime(replacement, ns=(fixed_ns, fixed_ns))
    os.replace(replacement, cred_path)
    new_st = os.stat(cred_path)
    assert new_st.st_ino != orig_st.st_ino
    assert new_st.st_mtime_ns == orig_st.st_mtime_ns
    assert new_st.st_size == orig_st.st_size

    second = broker.resolve(cached_ref)
    assert second is not None
    assert second.reveal() == "secret_BBB"

    # Dotenv parsing must NOT interpolate process os.environ into isolated broker calls.
    monkeypatch.setenv("MP_TEST_LEAKED_ENV", "PROCESS_ENV_SECRET_SHOULD_NOT_BLEED")
    dotenv_path = tmp_path / "no_interp.env"
    dotenv_path.write_text('API_KEY="${MP_TEST_LEAKED_ENV}"\n', encoding="utf-8")
    os.chmod(dotenv_path, 0o600)
    isolated_broker = CredentialBroker(env={})
    dotenv_val = isolated_broker.resolve(
        SecretRef(name="dotenv_iso", source="dotenv_key", location=str(dotenv_path), key="API_KEY")
    )
    assert dotenv_val is not None
    assert dotenv_val.reveal() == "${MP_TEST_LEAKED_ENV}"
    assert "PROCESS_ENV_SECRET_SHOULD_NOT_BLEED" not in dotenv_val.reveal()

    # SecretRef validation error must never echo raw invalid input values (hide_input_in_errors=True).
    raw_secret_input = "SECRET_SHOULD_NOT_ECHO_IN_VALIDATION_ERROR_42"
    with pytest.raises(ValidationError) as ref_exc:
        SecretRef(
            name="bad",
            source=raw_secret_input,  # type: ignore[arg-type]
            location="API_KEY",
        )
    assert raw_secret_input not in str(ref_exc.value)


# ---------------------------------------------------------------------------
# mpcore.sqlite
# ---------------------------------------------------------------------------


def test_sqlite_store_wal_and_idempotent_migrations(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    callback_runs = {"count": 0}

    def _m2(conn: sqlite3.Connection) -> None:
        callback_runs["count"] += 1
        conn.execute("INSERT INTO notes (id, body) VALUES (1, 'seed')")

    migrations = [
        Migration(1, "create_notes", "CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL);"),
        Migration(2, "seed_note", _m2),
    ]

    store1 = SqliteStore(db_path, migrations)
    try:
        journal_mode = store1.read(lambda c: c.execute("PRAGMA journal_mode").fetchone()[0])
        assert str(journal_mode).lower() == "wal"
        fk_mode = store1.read(lambda c: c.execute("PRAGMA foreign_keys").fetchone()[0])
        assert int(fk_mode) == 1
        row = store1.read(lambda c: c.execute("SELECT body FROM notes WHERE id = 1").fetchone())
        assert row["body"] == "seed"
        assert callback_runs["count"] == 1
    finally:
        store1.close()

    # Re-opening with identical migrations must not re-run applied versions.
    store2 = SqliteStore(db_path, migrations)
    try:
        assert callback_runs["count"] == 1
        versions = store2.read(
            lambda c: [r[0] for r in c.execute("SELECT version FROM schema_migrations ORDER BY version")]
        )
        assert versions == [1, 2]
    finally:
        store2.close()


def test_cas_table_monotonic_revs_conflicts_dedup_and_delete(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "cas.db")
    try:
        table = CasTable(store, "reading_state", op_dedup_limit=4)
        assert table.get("doc1") is None
        assert table.list_all() == []

        # Initial insert with expected_rev=None.
        r1 = table.put_cas("doc1", {"page": 1}, None, op_id="op-1", now_ms=10_000)
        assert r1.accepted is True
        assert r1.conflict is False
        assert r1.deduped is False
        assert r1.rev == 10_000
        assert table.get("doc1") == (10_000, {"page": 1})

        # Repeated op_id is idempotently deduplicated without advancing revision.
        r1_dup = table.put_cas("doc1", {"page": 999}, None, op_id="op-1", now_ms=99_000)
        assert r1_dup.accepted is True
        assert r1_dup.deduped is True
        assert r1_dup.rev == 10_000
        assert r1_dup.value == {"page": 1}

        # Monotonic strictly increasing revision even if wall clock moves backward.
        r2 = table.put_cas("doc1", {"page": 2}, r1.rev, op_id="op-2", now_ms=9_000)
        assert r2.accepted is True
        assert r2.rev == 10_001

        # Negative control: stale expected_rev conflicts and MUST NOT overwrite newer value.
        conflict = table.put_cas("doc1", {"page": 1}, r1.rev, op_id="op-stale", now_ms=20_000)
        assert conflict.accepted is False
        assert conflict.conflict is True
        assert conflict.rev == 10_001
        assert conflict.value == {"page": 2}
        assert table.get("doc1") == (10_001, {"page": 2})

        # Negative control: inserting with expected_rev=None on existing key conflicts.
        exists_conflict = table.put_cas("doc1", {"page": 0}, None, now_ms=20_000)
        assert exists_conflict.accepted is False
        assert exists_conflict.conflict is True
        assert exists_conflict.rev == 10_001

        # Delete with stale rev fails closed; delete with matching rev succeeds and supports op_id dedup.
        bad_del = table.delete_cas("doc1", r1.rev, op_id="del-stale")
        assert bad_del.accepted is False
        assert bad_del.conflict is True
        assert table.get("doc1") == (10_001, {"page": 2})

        ok_del = table.delete_cas("doc1", r2.rev, op_id="del-1")
        assert ok_del.accepted is True
        assert ok_del.rev > r2.rev
        assert table.get("doc1") is None

        dup_del = table.delete_cas("doc1", r2.rev, op_id="del-1")
        assert dup_del.accepted is True
        assert dup_del.deduped is True
        assert dup_del.rev == ok_del.rev

        # Re-inserting after delete keeps revision strictly greater than tombstone rev.
        re_ins = table.put_cas("doc1", {"page": 3}, None, now_ms=10_000)
        assert re_ins.accepted is True
        assert re_ins.rev == ok_del.rev + 1
        assert table.list_all() == [("doc1", re_ins.rev, {"page": 3})]
    finally:
        store.close()


def test_sqlite_concurrent_migrations_multistatement_and_cas_hardening(tmp_path: Path) -> None:
    db_path = tmp_path / "concurrent.db"
    run_lock = threading.Lock()
    callback_runs = {"count": 0}
    barrier = threading.Barrier(4)
    errors: list[BaseException] = []
    stores: list[SqliteStore] = []

    def _seed_once(conn: sqlite3.Connection) -> None:
        time.sleep(0.03)
        with run_lock:
            callback_runs["count"] += 1
        conn.execute("INSERT INTO items (id, label) VALUES (1, 'only-once')")

    migrations = [
        # Single-line multi-statement migration plus semicolon inside string literal.
        Migration(
            1,
            "multi_stmt_single_line",
            "CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT NOT NULL); "
            "CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT NOT NULL); "
            "INSERT INTO meta (k, v) VALUES ('semi', 'a;b');",
        ),
        Migration(2, "seed_once", _seed_once),
    ]

    def _open_store() -> None:
        try:
            barrier.wait(timeout=5.0)
            st = SqliteStore(db_path, migrations, busy_timeout_ms=5000)
            with run_lock:
                stores.append(st)
        except BaseException as exc:
            with run_lock:
                errors.append(exc)

    threads = [threading.Thread(target=_open_store) for _ in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=10.0)
        assert not th.is_alive()

    try:
        assert errors == []
        assert len(stores) == 4
        assert callback_runs["count"] == 1
        meta_val = stores[0].read(lambda c: c.execute("SELECT v FROM meta WHERE k = 'semi'").fetchone()[0])
        assert meta_val == "a;b"
        item_count = stores[0].read(lambda c: c.execute("SELECT COUNT(*) FROM items").fetchone()[0])
        assert item_count == 1
    finally:
        for st in stores:
            st.close()

    # CasTable strict int checks, (key, op_kind, op_id) scoping, and op_dedup_limit == 0.
    cas_store = SqliteStore(tmp_path / "cas_hard.db")
    try:
        table = CasTable(cas_store, "docs", op_dedup_limit=16)

        # Reject bool and non-int for expected_rev / now_ms / op_dedup_limit.
        with pytest.raises(TypeError):
            table.put_cas("k1", {"v": 1}, True)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            table.put_cas("k1", {"v": 1}, None, now_ms=True)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            table.put_cas("k1", {"v": 1}, "1")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            table.delete_cas("k1", True)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            CasTable(cas_store, "docs_bad", op_dedup_limit=True)  # type: ignore[arg-type]

        # Same op_id across different keys MUST NOT cross-bleed cached results.
        a_put = table.put_cas("doc-a", {"n": 1}, None, op_id="shared-op", now_ms=1000)
        b_put = table.put_cas("doc-b", {"n": 2}, None, op_id="shared-op", now_ms=1000)
        assert a_put.accepted is True and a_put.deduped is False and a_put.key == "doc-a"
        assert b_put.accepted is True and b_put.deduped is False and b_put.key == "doc-b"
        assert b_put.value == {"n": 2}
        assert table.get("doc-a") == (1000, {"n": 1})
        assert table.get("doc-b") == (1000, {"n": 2})

        # Same op_id on same key but different op_kind (put vs delete) MUST NOT cross-bleed.
        a_del = table.delete_cas("doc-a", a_put.rev, op_id="shared-op")
        assert a_del.accepted is True and a_del.deduped is False
        assert table.get("doc-a") is None

        # Exact replay of (doc-a, delete, shared-op) IS deduplicated.
        a_del_dup = table.delete_cas("doc-a", a_put.rev, op_id="shared-op")
        assert a_del_dup.accepted is True and a_del_dup.deduped is True and a_del_dup.rev == a_del.rev

        # Re-attaching with op_dedup_limit=0 prunes existing dedup rows and disables further dedup.
        no_dedup = CasTable(cas_store, "docs", op_dedup_limit=0)
        remaining_ops = cas_store.read(lambda c: c.execute("SELECT COUNT(*) FROM docs_ops").fetchone()[0])
        assert remaining_ops == 0

        ins = no_dedup.put_cas("doc-c", {"n": 10}, None, op_id="op-zero", now_ms=2000)
        assert ins.accepted is True and ins.deduped is False
        # Without dedup, repeating the insert with expected_rev=None conflicts instead of replaying.
        replay = no_dedup.put_cas("doc-c", {"n": 10}, None, op_id="op-zero", now_ms=2001)
        assert replay.accepted is False and replay.conflict is True and replay.deduped is False
        assert cas_store.read(lambda c: c.execute("SELECT COUNT(*) FROM docs_ops").fetchone()[0]) == 0
    finally:
        cas_store.close()
