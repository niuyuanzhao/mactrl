"""Isolated tests for the yolonot-keep-approvals LaunchAgent job."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from mpclaude.yolonot_approvals import main as yolonot_main, prune_denied_markers


def test_prune_denied_markers_unlinks_only_regular_denied_and_refuses_symlinks(tmp_path: Path, capsys) -> None:
    real_tmp = tmp_path.resolve()
    data_root = real_tmp / "data"
    sessions = data_root / "gateway" / ".yolonot" / "sessions"
    sessions.mkdir(parents=True)

    denied_a = sessions / "sess1_abc.denied"
    denied_mode0 = sessions / "sess2_zero.denied"
    approved_a = sessions / "sess1_abc.approved"
    backup_denied = sessions / "sess1_abc.denied.off"
    other = sessions / "decisions.jsonl"
    denied_a.write_text("rm -rf /\n", encoding="utf-8")
    denied_mode0.write_text("cat /etc/passwd\n", encoding="utf-8")
    denied_mode0.chmod(0o000)
    approved_a.write_text("pytest\n", encoding="utf-8")
    backup_denied.write_text("keep backup\n", encoding="utf-8")
    other.write_text("{}\n", encoding="utf-8")

    outside_target = real_tmp / "outside.denied"
    outside_target.write_text("sensitive\n", encoding="utf-8")
    symlink_denied = sessions / "escape.denied"
    os.symlink(outside_target, symlink_denied)

    outside_service = real_tmp / "external_svc"
    (outside_service / ".yolonot" / "sessions").mkdir(parents=True)
    outside_svc_denied = outside_service / ".yolonot" / "sessions" / "keep.denied"
    outside_svc_denied.write_text("do not delete\n", encoding="utf-8")
    os.symlink(outside_service, data_root / "linked_svc")

    summary = prune_denied_markers(data_root)
    assert summary["scanned_dirs"] == 1
    assert summary["removed_count"] == 2
    assert summary["preserved_approved"] == 1
    assert summary["skipped_symlinks"] == 2
    assert summary["errors"] == []

    assert not denied_a.exists()
    assert not denied_mode0.exists()
    assert approved_a.read_text(encoding="utf-8") == "pytest\n"
    assert backup_denied.read_text(encoding="utf-8") == "keep backup\n"
    assert other.read_text(encoding="utf-8") == "{}\n"
    assert symlink_denied.is_symlink()
    assert outside_target.read_text(encoding="utf-8") == "sensitive\n"
    assert outside_svc_denied.read_text(encoding="utf-8") == "do not delete\n"

    root_link = real_tmp / "root_link"
    os.symlink(data_root, root_link)
    with pytest.raises(ValueError, match="symlink"):
        prune_denied_markers(root_link)

    parent_link = real_tmp / "parent_link"
    os.symlink(real_tmp, parent_link)
    with pytest.raises(ValueError, match="symlink"):
        prune_denied_markers(parent_link / "data")

    rc = yolonot_main(["--data-root", str(real_tmp / "does-not-exist"), "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["removed_count"] == 0


def test_yolonot_cli_is_silent_when_idle_and_reads_env_root(tmp_path: Path, monkeypatch, capsys) -> None:
    real_tmp = tmp_path.resolve()
    sessions = real_tmp / "ucp" / ".yolonot" / "sessions"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("DOCKER_DATA_ROOT", str(real_tmp))
    assert yolonot_main([]) == 0
    assert capsys.readouterr().out == ""
    (sessions / "s1.denied").write_text("cmd\n")
    assert yolonot_main([]) == 0
    assert "removed 1 denial records" in capsys.readouterr().out
