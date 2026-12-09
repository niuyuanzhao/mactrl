"""Cutover-only migration of the legacy data directory, planned from metadata and applied idempotently."""

from __future__ import annotations

import errno
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from mpcontainers import datadirs
from mpcontainers.datadirs import (SF_DATALESS, MigrationBlockedError, apply_legacy_migration,
                                   plan_legacy_migration, prepare_data_dirs)
from mpcontainers.settings import LegacyMove

MOVES = [LegacyMove(source="legacy-bifrost", target="bifrost"),
         LegacyMove(source="legacy-pg", target="bifrost-pg"),
         LegacyMove(source="legacy-graph", target="graphiti"),
         LegacyMove(source="legacy-search/cache", target="search-rag/cache"),
         LegacyMove(source="never-existed", target="unused")]


def legacy_tree(root: Path) -> None:
    (root / "legacy-bifrost" / "logs").mkdir(parents=True)
    (root / "legacy-bifrost" / "config.db").write_bytes(b"sqlite")
    (root / "legacy-pg" / "base").mkdir(parents=True)
    (root / "legacy-pg" / "PG_VERSION").write_text("16\n")
    (root / "legacy-graph" / "data").mkdir(parents=True)
    (root / "legacy-graph" / "data" / "dump.rdb").write_bytes(b"redis")
    (root / "legacy-search" / "cache" / "pdf").mkdir(parents=True)
    (root / "legacy-search" / "key-projection").mkdir()


def test_plan_classifies_moves_and_apply_is_idempotent(tmp_path):
    legacy, root = tmp_path / "legacy", tmp_path / "data"
    legacy_tree(legacy)
    prepare_data_dirs(root, ["bifrost"])  # An empty target created by an earlier sync is replaceable.
    plan = plan_legacy_migration(legacy, root, MOVES)
    actions = {Path(step.source).name: step.action for step in plan.steps}
    assert actions == {"legacy-bifrost": "move", "legacy-pg": "move", "legacy-graph": "move",
                       "cache": "move", "never-existed": "absent"}
    assert plan.ready and len(plan.pending) == 4
    inode = (legacy / "legacy-pg").stat().st_ino
    stopped = []
    final = apply_legacy_migration(legacy, root, MOVES, ensure_stopped=lambda: stopped.append(1), clock=lambda: 42)
    assert stopped == [1]
    assert {step.action for step in final.steps} == {"done", "absent"}
    assert (root / "bifrost" / "config.db").read_bytes() == b"sqlite"
    assert (root / "bifrost-pg").stat().st_ino == inode  # Renamed in place, not copied.
    assert (root / "graphiti" / "data" / "dump.rdb").read_bytes() == b"redis"
    assert (root / "search-rag" / "cache" / "pdf").is_dir()
    assert (legacy / "legacy-search" / "key-projection").is_dir()  # Undeclared paths stay behind.
    receipt = json.loads((root / ".migration.json").read_text())
    assert receipt[0]["at"] == 42 and len(receipt[0]["moved"]) == 4

    again = apply_legacy_migration(legacy, root, MOVES, ensure_stopped=lambda: pytest.fail("no work to do"))
    assert again == plan_legacy_migration(legacy, root, MOVES)
    assert len(json.loads((root / ".migration.json").read_text())) == 1


def test_conflicts_symlinks_and_cloud_placeholders_block_every_move(tmp_path):
    legacy, root = tmp_path / "legacy", tmp_path / "data"
    legacy_tree(legacy)
    (root / "graphiti").mkdir(parents=True)
    (root / "graphiti" / "existing").write_text("new data")
    plan = plan_legacy_migration(legacy, root, MOVES)
    assert {Path(s.source).name: s.action for s in plan.steps}["legacy-graph"] == "conflict"
    with pytest.raises(MigrationBlockedError, match="conflict"):
        apply_legacy_migration(legacy, root, MOVES, ensure_stopped=lambda: pytest.fail("must not run"))
    assert (legacy / "legacy-bifrost").is_dir() and not (root / "bifrost").exists()

    placeholder = legacy / "legacy-bifrost" / "config.db"
    real_lstat = os.lstat

    class Flags:
        def __init__(self, info):
            self._info = info
            self.st_flags = getattr(info, "st_flags", 0) | SF_DATALESS

        def __getattr__(self, name):
            return getattr(self._info, name)

    def lstat(path):
        info = real_lstat(path)
        return Flags(info) if Path(path) == placeholder else info

    (root / "graphiti" / "existing").unlink()
    blocked = plan_legacy_migration(legacy, root, MOVES, lstat=lstat)
    step = next(s for s in blocked.steps if s.source.endswith("legacy-bifrost"))
    assert step.action == "blocked_dataless" and "1 entries" in step.detail
    with pytest.raises(MigrationBlockedError, match="placeholders"):
        apply_legacy_migration(legacy, root, MOVES, ensure_stopped=lambda: None, lstat=lstat)

    (legacy / "legacy-graph").rename(tmp_path / "elsewhere")
    (legacy / "legacy-graph").symlink_to(tmp_path / "elsewhere")
    linked = plan_legacy_migration(legacy, root, MOVES)
    assert next(s for s in linked.steps if s.source.endswith("legacy-graph")).action == "blocked_symlink"


def test_running_legacy_containers_stop_the_migration_before_any_rename(tmp_path):
    legacy, root = tmp_path / "legacy", tmp_path / "data"
    legacy_tree(legacy)

    def still_running():
        raise RuntimeError("Legacy projects are still running: legacy_bifrost.")

    with pytest.raises(RuntimeError, match="still running"):
        apply_legacy_migration(legacy, root, MOVES, ensure_stopped=still_running)
    assert (legacy / "legacy-bifrost").is_dir() and not (root / "bifrost").exists()
    assert not (root / ".migration.json").exists()


def test_cross_device_targets_are_refused(tmp_path):
    legacy, root = tmp_path / "legacy", tmp_path / "data"
    legacy_tree(legacy)
    real_lstat = os.lstat

    class Device:
        def __init__(self, info):
            self._info = info
            self.st_dev = info.st_dev + 1

        def __getattr__(self, name):
            return getattr(self._info, name)

    def lstat(path):
        info = real_lstat(path)
        return Device(info) if Path(path) == tmp_path else info

    plan = plan_legacy_migration(legacy, root, MOVES[:1], lstat=lstat)
    assert plan.steps[0].action == "blocked_cross_device" and not plan.ready


def test_sync_skeleton_with_nested_empty_dirs_does_not_block_the_move(tmp_path):
    """sync creates graphiti/data and graphiti/logs before the cutover move; that skeleton is replaceable."""
    legacy, root = tmp_path / "legacy", tmp_path / "data"
    legacy_tree(legacy)
    prepare_data_dirs(root, ["graphiti/data", "graphiti/logs", "search-rag/cache", "bifrost-pg"])
    plan = plan_legacy_migration(legacy, root, MOVES)
    assert {Path(s.source).name: s.action for s in plan.steps} == {
        "legacy-bifrost": "move", "legacy-pg": "move", "legacy-graph": "move", "cache": "move",
        "never-existed": "absent"}
    assert plan.ready
    apply_legacy_migration(legacy, root, MOVES, ensure_stopped=lambda: None, clock=lambda: 1)
    assert (root / "graphiti" / "data" / "dump.rdb").read_bytes() == b"redis"
    assert not (root / "graphiti" / "logs").exists()  # The legacy tree replaced the skeleton; sync recreates it.


@pytest.mark.parametrize("entry", ["file", "symlink", "nested-file"])
def test_skeleton_with_any_non_directory_entry_is_a_conflict(tmp_path, entry):
    legacy, root = tmp_path / "legacy", tmp_path / "data"
    legacy_tree(legacy)
    prepare_data_dirs(root, ["graphiti/data", "graphiti/logs"])
    if entry == "file":
        (root / "graphiti" / ".DS_Store").write_bytes(b"x")
    elif entry == "symlink":
        (root / "graphiti" / "logs" / "link").symlink_to(tmp_path, target_is_directory=True)
    else:
        (root / "graphiti" / "data" / "dump.rdb").write_bytes(b"new")
    plan = plan_legacy_migration(legacy, root, MOVES)
    assert {Path(s.source).name: s.action for s in plan.steps}["legacy-graph"] == "conflict"
    with pytest.raises(MigrationBlockedError):
        apply_legacy_migration(legacy, root, MOVES, ensure_stopped=lambda: pytest.fail("must not run"))
    assert (legacy / "legacy-graph" / "data" / "dump.rdb").read_bytes() == b"redis"


def test_zero_block_nonempty_regular_file_is_classified_as_dataless(tmp_path):
    legacy, root = tmp_path / "legacy", tmp_path / "data"
    legacy_tree(legacy)
    target_file = legacy / "legacy-pg" / "PG_VERSION"
    real_lstat = os.lstat

    class ZeroBlockStat:
        def __init__(self, info):
            self._info = info
            self.st_flags = 0
            self.st_blocks = 0

        def __getattr__(self, name):
            return getattr(self._info, name)

    def lstat(path):
        info = real_lstat(path)
        return ZeroBlockStat(info) if Path(path) == target_file else info

    plan = plan_legacy_migration(legacy, root, MOVES, lstat=lstat)
    step = next(s for s in plan.steps if s.source.endswith("legacy-pg"))
    assert step.action == "blocked_dataless" and "1 entries" in step.detail
    assert not plan.ready


@pytest.mark.parametrize("err_code", [errno.EDEADLK, errno.EXDEV])
def test_edeadlk_and_exdev_fallback_clones_strips_xattrs_verifies_and_parks_source(tmp_path, err_code):
    legacy, root = tmp_path / "legacy", tmp_path / "data"
    legacy_tree(legacy)
    (legacy / "legacy-pg" / "base" / "16384").write_bytes(b"pg-table-bytes")
    # Best-effort tainted xattrs when supported by the temp filesystem.
    xattr_applied = False
    if hasattr(os, "setxattr"):
        try:
            os.setxattr(legacy / "legacy-pg", "com.apple.fileprovider.dir#N", b"1")
            os.setxattr(legacy / "legacy-pg" / "PG_VERSION", "com.apple.quarantine", b"0081;0000;test;")
            xattr_applied = True
        except OSError:
            xattr_applied = False

    def failing_rename(src: Path, dst: Path) -> None:
        raise OSError(err_code, os.strerror(err_code), str(src), None, str(dst))

    final = apply_legacy_migration(
        legacy, root, MOVES, ensure_stopped=lambda: None, clock=lambda: 99, rename_fn=failing_rename,
    )
    assert {step.action for step in final.steps} == {"done", "absent"}
    assert (root / "bifrost" / "config.db").read_bytes() == b"sqlite"
    assert (root / "bifrost-pg" / "PG_VERSION").read_text() == "16\n"
    assert (root / "bifrost-pg" / "base" / "16384").read_bytes() == b"pg-table-bytes"
    assert (root / "graphiti" / "data" / "dump.rdb").read_bytes() == b"redis"
    assert (root / "search-rag" / "cache" / "pdf").is_dir()
    # Sources were parked in legacy_root/.migrated/ as rollback copies.
    assert not (legacy / "legacy-pg").exists()
    assert (legacy / ".migrated" / "legacy-pg" / "PG_VERSION").read_text() == "16\n"
    assert (legacy / ".migrated" / "legacy-search" / "cache" / "pdf").is_dir()
    # Staging directory cleaned up cleanly.
    assert not (root / ".migrate-staging").exists()
    # Tainted xattrs stripped from relocated copy.
    if xattr_applied and hasattr(os, "listxattr"):
        assert "com.apple.fileprovider.dir#N" not in os.listxattr(root / "bifrost-pg")
        assert "com.apple.quarantine" not in os.listxattr(root / "bifrost-pg" / "PG_VERSION")
    receipt = json.loads((root / ".migration.json").read_text())
    assert len(receipt) == 1 and receipt[0]["at"] == 99 and len(receipt[0]["moved"]) == 4
    assert all(entry["method"] == "cow-clone" and "parked" in entry for entry in receipt[0]["moved"])
    # Second run is a no-op.
    assert apply_legacy_migration(legacy, root, MOVES, ensure_stopped=lambda: pytest.fail("no work")) == final


def test_cow_clone_verification_failure_cleans_staging_and_preserves_source(tmp_path):
    legacy, root = tmp_path / "legacy", tmp_path / "data"
    legacy_tree(legacy)

    def failing_rename(src: Path, dst: Path) -> None:
        raise OSError(errno.EDEADLK, "Resource deadlock avoided", str(src), None, str(dst))

    def corrupt_clone(src: Path, staging: Path) -> None:
        staging.mkdir(parents=True)
        # Drop/truncate file bytes so byte/count verification must fail.
        (staging / "config.db").write_bytes(b"short")

    with pytest.raises(RuntimeError, match="verification mismatch"):
        apply_legacy_migration(
            legacy, root, MOVES[:1], ensure_stopped=lambda: None,
            rename_fn=failing_rename, clone_fn=corrupt_clone,
        )
    assert not (root / ".migrate-staging").exists()
    assert not (root / "bifrost").exists()
    assert (legacy / "legacy-bifrost" / "config.db").read_bytes() == b"sqlite"
    assert not (root / ".migration.json").exists()


def test_cow_clone_error_cleans_staging_and_persists_completed_steps_in_receipt(tmp_path):
    legacy, root = tmp_path / "legacy", tmp_path / "data"
    legacy_tree(legacy)
    seen: list[str] = []

    def fail_on_third(src: Path, dst: Path) -> None:
        seen.append(src.name)
        if len(seen) == 3:
            raise OSError(errno.EDEADLK, "Resource deadlock avoided", str(src), None, str(dst))
        os.rename(src, dst)

    def exploding_clone(src: Path, staging: Path) -> None:
        (staging / "partial").mkdir(parents=True)
        (staging / "partial" / "half.bin").write_bytes(b"partial")
        raise OSError(errno.EIO, "simulated clone failure")

    with pytest.raises(OSError, match="simulated clone failure"):
        apply_legacy_migration(
            legacy, root, MOVES, ensure_stopped=lambda: None, clock=lambda: 77,
            rename_fn=fail_on_third, clone_fn=exploding_clone,
        )
    # Staging cleaned up; third target absent and third source intact.
    assert not (root / ".migrate-staging").exists()
    assert not (root / "graphiti").exists()
    assert (legacy / "legacy-graph" / "data" / "dump.rdb").read_bytes() == b"redis"
    # First 2 moves WERE already persisted to .migration.json before step 3 failed!
    receipt = json.loads((root / ".migration.json").read_text())
    assert len(receipt) == 1 and receipt[0]["at"] == 77
    assert len(receipt[0]["moved"]) == 2
    assert [m["to"] for m in receipt[0]["moved"]] == [str(root / "bifrost"), str(root / "bifrost-pg")]
    # Retrying with a working relocator completes the remaining 2 moves cleanly.
    final = apply_legacy_migration(legacy, root, MOVES, ensure_stopped=lambda: None, clock=lambda: 88)
    assert {step.action for step in final.steps} == {"done", "absent"}
    receipt2 = json.loads((root / ".migration.json").read_text())
    assert len(receipt2) == 2 and len(receipt2[1]["moved"]) == 2


def _copytree_clone(src: Path, staging: Path) -> None:
    """Portable stand-in for the APFS CoW clone with the same contract: it creates ``staging`` as a full copy."""
    shutil.copytree(src, staging, symlinks=True)


def test_sm06_clone_plan_and_atomic_cow_clone_preserve_legacy_source_and_is_idempotent(tmp_path):
    legacy, root = tmp_path / "legacy", tmp_path / "data"
    legacy_tree(legacy)
    prepare_data_dirs(root, ["bifrost"])  # Empty skeleton is replaceable in --clone mode too.

    plan = plan_legacy_migration(legacy, root, MOVES, clone=True)
    actions = {Path(step.source).name: step.action for step in plan.steps}
    assert actions == {
        "legacy-bifrost": "clone",
        "legacy-pg": "clone",
        "legacy-graph": "clone",
        "cache": "clone",
        "never-existed": "absent",
    }
    assert plan.ready and len(plan.pending) == 4
    assert all("source retained" in step.detail for step in plan.pending)
    assert not (root / "bifrost" / "config.db").exists()

    stopped: list[int] = []
    final = apply_legacy_migration(
        legacy, root, MOVES, ensure_stopped=lambda: stopped.append(1), clock=lambda: 123, clone=True,
        clone_fn=_copytree_clone,
    )
    assert stopped == [1]
    assert {step.action for step in final.steps} == {"done", "absent"}

    # Cloned targets have full data AND legacy sources are 100% preserved in place for instant rollback.
    assert (root / "bifrost" / "config.db").read_bytes() == b"sqlite"
    assert (root / "bifrost-pg" / "PG_VERSION").read_text() == "16\n"
    assert (root / "graphiti" / "data" / "dump.rdb").read_bytes() == b"redis"
    assert (root / "search-rag" / "cache" / "pdf").is_dir()
    assert (legacy / "legacy-bifrost" / "config.db").read_bytes() == b"sqlite"
    assert (legacy / "legacy-pg" / "PG_VERSION").read_text() == "16\n"
    assert (legacy / "legacy-graph" / "data" / "dump.rdb").read_bytes() == b"redis"
    assert (legacy / "legacy-search" / "cache" / "pdf").is_dir()
    assert not (legacy / ".migrated").exists()
    assert not (root / ".migrate-staging").exists()

    # Mutating cloned target must not mutate the retained legacy source (APFS CoW isolation).
    (root / "bifrost" / "config.db").write_bytes(b"new-sqlite-data")
    assert (legacy / "legacy-bifrost" / "config.db").read_bytes() == b"sqlite"

    # Receipt records method="apfs-clone" and source_retained=True.
    receipt = json.loads((root / ".migration.json").read_text())
    assert len(receipt) == 1 and receipt[0]["at"] == 123
    assert all(m["method"] == "apfs-clone" and m.get("source_retained") is True for m in receipt[0]["moved"])
    assert all("parked" not in m for m in receipt[0]["moved"])

    # Re-running with clone=True is idempotent and does not stop containers or rewrite receipt.
    again = apply_legacy_migration(
        legacy, root, MOVES, ensure_stopped=lambda: pytest.fail("no work to do"), clone=True,
    )
    assert again == plan_legacy_migration(legacy, root, MOVES, clone=True)
    assert len(json.loads((root / ".migration.json").read_text())) == 1

    # Running default move mode after --clone still fails closed as conflict (protects both trees).
    move_plan = plan_legacy_migration(legacy, root, MOVES, clone=False)
    assert not move_plan.ready
    assert all(step.action in ("conflict", "absent") for step in move_plan.steps)


def test_sm06_clone_failure_cleans_staging_and_leaves_no_partial_target(tmp_path, monkeypatch):
    legacy, root = tmp_path / "legacy", tmp_path / "data"
    legacy_tree(legacy)
    seen: list[str] = []

    def fail_on_second(src: Path, staging: Path) -> None:
        seen.append(src.name)
        if len(seen) == 2:
            (staging / "partial").mkdir(parents=True)
            (staging / "partial" / "half.bin").write_bytes(b"corrupt")
            raise OSError(errno.EIO, "APFS COW clone failed: Operation not supported")
        shutil.copytree(src, staging, symlinks=True)

    with pytest.raises(OSError, match="APFS COW clone failed"):
        apply_legacy_migration(
            legacy, root, MOVES, ensure_stopped=lambda: None, clock=lambda: 55,
            clone_fn=fail_on_second, clone=True,
        )

    assert not (root / ".migrate-staging").exists()
    assert not (root / "bifrost-pg").exists()
    assert (legacy / "legacy-pg" / "PG_VERSION").read_text() == "16\n"
    assert (legacy / "legacy-bifrost" / "config.db").read_bytes() == b"sqlite"
    receipt = json.loads((root / ".migration.json").read_text())
    assert len(receipt) == 1 and len(receipt[0]["moved"]) == 1

    # Non-macOS / unsupported CoW must fail closed with actionable guidance instead of silent copy.
    monkeypatch.setattr(datadirs.sys, "platform", "linux")
    with pytest.raises(OSError, match="use default move"):
        datadirs._cow_clone_dir(legacy / "legacy-pg", root / "never-created", strict_apfs=True)
    assert not (root / "never-created").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="APFS strict clone is a macOS-only contract")
def test_sm06_strict_clone_refuses_non_apfs_volume_without_writing(tmp_path, monkeypatch):
    source, staging = tmp_path / "legacy-pg", tmp_path / "never-staged"
    source.mkdir()
    (source / "PG_VERSION").write_text("16\n")
    # `cp -c` silently degrades to a full copy on non-APFS volumes, so the strict path must refuse first.
    monkeypatch.setattr(datadirs, "_fs_type", lambda path: "hfs")
    with pytest.raises(OSError, match="found hfs.*use default move"):
        datadirs._cow_clone_dir(source, staging, strict_apfs=True)
    assert not staging.exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="APFS CoW clone is macOS-only")
def test_sm06_real_apfs_cow_clone_on_macos_retains_source(tmp_path):
    if datadirs._fs_type(tmp_path) != "apfs":
        pytest.skip("temporary directory is not on an APFS volume")
    legacy, root = tmp_path / "legacy", tmp_path / "data"
    legacy_tree(legacy)
    final = apply_legacy_migration(
        legacy, root, MOVES[:1], ensure_stopped=lambda: None, clock=lambda: 9, clone=True,
    )
    assert {step.action for step in final.steps} == {"done"}
    assert (root / "bifrost" / "config.db").read_bytes() == b"sqlite"
    assert (legacy / "legacy-bifrost" / "config.db").read_bytes() == b"sqlite"
    assert not (root / ".migrate-staging").exists()
