"""ReleaseLease: the long-running consumer's pinned Claude binary (legacy explainer pin + lease + upgrade check)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from mpclaude.session_supervisor_claude import claude_release_lease
from mpclaude.supervisor import ReleaseError, ReleaseLease, delete_release, prune_releases


def _install(source: Path, version: str) -> None:
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(f"#!/bin/sh\necho '{version} (Claude Code)'\n")
    source.chmod(0o700)


def test_lease_pins_by_version_and_sha256_and_blocks_cleanup(tmp_path):
    source = tmp_path / "Caskroom" / "claude"
    _install(source, "2.1.300")
    holder = claude_release_lease(source, tmp_path / "pins")
    assert holder.source_upgraded() is False and holder.current is None
    pinned = holder.acquire()
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    assert pinned.version == "2.1.300" and pinned.digest == digest
    assert pinned.binary == tmp_path / "pins" / "versions" / f"2.1.300-{digest[:16]}" / "claude"
    assert pinned.binary.read_bytes() == source.read_bytes()
    with pytest.raises(BlockingIOError):
        delete_release(pinned.binary)
    assert prune_releases(tmp_path / "pins" / "versions", set()) == []
    source.unlink()
    assert holder.source_upgraded() is False and pinned.binary.exists()


def test_upgrade_is_detected_and_reacquire_moves_the_lease(tmp_path):
    source = tmp_path / "bin" / "claude"
    _install(source, "2.1.300")
    holder = claude_release_lease(source, tmp_path / "pins")
    old = holder.acquire()
    assert holder.source_upgraded() is False
    _install(source, "2.1.301")
    assert holder.source_upgraded() is True
    new = holder.acquire()
    assert new.version == "2.1.301" and new.binary != old.binary and holder.source_upgraded() is False
    assert prune_releases(tmp_path / "pins" / "versions", {str(new.binary)}) == [old.binary.parent.name]
    holder.release()
    assert holder.current is None
    delete_release(new.binary)


def test_tampered_copy_or_lying_version_fails_and_keeps_the_previous_lease(tmp_path):
    source = tmp_path / "bin" / "claude"
    _install(source, "2.1.300")
    holder = claude_release_lease(source, tmp_path / "pins")
    first = holder.acquire()
    _install(source, "2.1.302")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    planted = tmp_path / "pins" / "versions" / f"2.1.302-{digest[:16]}" / "claude"
    planted.parent.mkdir(parents=True)
    planted.write_text("#!/bin/sh\necho 'tampered'\n")
    with pytest.raises(ReleaseError, match="pinned_binary_changed"):
        holder.acquire()
    assert holder.current == first
    with pytest.raises(BlockingIOError):
        delete_release(first.binary)

    versions = iter(["2.1.303", "2.1.999"])
    lying = ReleaseLease(source, tmp_path / "other", version_of=lambda path: next(versions))
    with pytest.raises(ReleaseError, match="pinned_version_mismatch"):
        lying.acquire()
    assert lying.current is None
