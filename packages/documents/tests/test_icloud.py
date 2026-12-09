"""iCloud materialization: thread-scoped policy, tool hook planning and budgets, fetch-before-read, self-check."""

from __future__ import annotations

import concurrent.futures
import os
import stat
import sys
import time
from pathlib import Path

import pytest

from mpcore.fs import SF_DATALESS
from mpdocuments import icloud


class FakeDisk:
    """Fake stat/fetch pair: paths in ``dataless`` report SF_DATALESS until fetched."""

    def __init__(self, dataless: set[str], *, fail: set[str] | None = None, delay: float = 0.0) -> None:
        self.dataless = set(dataless)
        self.fail = fail or set()
        self.delay = delay
        self.fetched: list[str] = []

    def stat(self, path: str) -> os.stat_result:
        st = os.stat(path)
        flags = SF_DATALESS if os.path.realpath(path) in self.dataless else 0
        fields = list(st[:10])
        return _Stat(fields, flags)

    def fetch(self, path: str) -> tuple[float, int]:
        time.sleep(self.delay)
        if path in self.fail:
            raise OSError("iCloud refused")
        self.fetched.append(path)
        self.dataless.discard(os.path.realpath(path))
        return 0.01, os.stat(path).st_size


class _Stat:
    def __init__(self, fields: list[int], flags: int) -> None:
        (self.st_mode, self.st_ino, self.st_dev, self.st_nlink, self.st_uid, self.st_gid, self.st_size,
         self.st_atime, self.st_mtime, self.st_ctime) = fields
        self.st_flags = flags


def _fetcher(disk: FakeDisk) -> icloud.ICloudFetcher:
    return icloud.ICloudFetcher(fetch_fn=disk.fetch, stat_fn=disk.stat, initializer=None,
                                policy_fn=lambda scope: icloud.IOPOL_ON if scope == icloud.IOPOL_THREAD else 0)


def test_ensure_local_fetches_only_placeholders_and_reports_failures(tmp_path: Path) -> None:
    local = tmp_path / "local.pdf"
    cloud = tmp_path / "cloud.pdf"
    broken = tmp_path / "broken.pdf"
    for item in (local, cloud, broken):
        item.write_bytes(b"%PDF-1.4\n")
    disk = FakeDisk({str(cloud.resolve()), str(broken.resolve())}, fail={str(broken)})
    fetcher = _fetcher(disk)
    try:
        assert fetcher.ensure_local(local) is None and disk.fetched == []
        assert fetcher.ensure_local(cloud) is None and disk.fetched == [str(cloud)]
        message = fetcher.ensure_local(broken)
        assert message == "此文件位于 iCloud，未能下载：iCloud refused\n"
    finally:
        fetcher.close()


def test_hook_materializes_target_and_stays_silent_on_success(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    target = root / "paper.tex"
    target.write_text("\\section{A}", encoding="utf-8")
    secret = root / "deploy.env"
    secret.write_text("TOKEN=x", encoding="utf-8")
    tokenizer = root / "tokenizers" / "notes.txt"
    tokenizer.parent.mkdir()
    tokenizer.write_text("ok", encoding="utf-8")
    disk = FakeDisk({str(target), str(secret), str(tokenizer)})
    fetcher = _fetcher(disk)
    try:
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": "paper.tex"},
                   "cwd": str(root)}
        assert icloud.handle_pretooluse_hook(payload, roots=[root], fetcher=fetcher) == {}
        assert disk.fetched == [str(target)]
        # Sensitive basenames are never materialized; a directory named like a token word is fine.
        secret_payload = {**payload, "tool_input": {"file_path": str(secret)}}
        assert icloud.handle_pretooluse_hook(secret_payload, roots=[root], fetcher=fetcher) == {}
        assert str(secret) not in disk.fetched
        token_dir_payload = {**payload, "tool_input": {"file_path": str(tokenizer)}}
        icloud.handle_pretooluse_hook(token_dir_payload, roots=[root], fetcher=fetcher)
        assert str(tokenizer) in disk.fetched
        # Outside every root, other tools, or other events: no-op.
        outside = {**payload, "tool_input": {"file_path": "/etc/hosts"}}
        assert icloud.handle_pretooluse_hook(outside, roots=[root], fetcher=fetcher) == {}
        assert icloud.handle_pretooluse_hook({**payload, "tool_name": "Bash"}, roots=[root], fetcher=fetcher) == {}
        assert icloud.handle_pretooluse_hook({**payload, "hook_event_name": "PostToolUse"}, roots=[root],
                                             fetcher=fetcher) == {}
    finally:
        fetcher.close()


def test_hook_reports_failures_and_directory_budget(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    broken = root / "broken.md"
    broken.write_text("x", encoding="utf-8")
    disk = FakeDisk({str(broken)}, fail={str(broken)})
    fetcher = _fetcher(disk)
    try:
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": str(broken)}}
        out = icloud.handle_pretooluse_hook(payload, roots=[root], fetcher=fetcher)
        context = out["hookSpecificOutput"]["additionalContext"]
        assert out["hookSpecificOutput"]["hookEventName"] == "PreToolUse" and "iCloud refused" in context
        assert "permissionDecision" not in out["hookSpecificOutput"]

        grep_dir = root / "src"
        grep_dir.mkdir()
        for index in range(5):
            (grep_dir / f"m{index}.py").write_text("x", encoding="utf-8")
        (grep_dir / "image.png").write_bytes(b"x")
        (grep_dir / "node_modules").mkdir()
        (grep_dir / "node_modules" / "dep.py").write_text("x", encoding="utf-8")
        disk.dataless |= {str(p.resolve()) for p in grep_dir.rglob("*") if p.is_file()}
        result = fetcher.materialize_for_tool("Grep", str(grep_dir), glob_pattern="*.py", base_root=str(root))
        assert result["downloaded"] == 5 and result["over_budget"] is False
        assert not any("node_modules" in item or item.endswith(".png") for item in disk.fetched)
        disk.dataless |= {str(p.resolve()) for p in grep_dir.glob("*.py")}
        over = fetcher.materialize_for_tool("Grep", str(grep_dir), base_root=str(root), max_dir_files=2)
        assert over["over_budget"] is True and over["skipped_reason"] == "dir_over_budget"
        note = icloud.format_hook_context(over, str(grep_dir))
        assert note.startswith("注意：目录 `src` 下待检索的 iCloud 云端占位符超过自动拉取预算（单次目录上限 128 个文件 / 16 MB）")
    finally:
        fetcher.close()


def test_single_file_size_budget_and_timeout(tmp_path: Path) -> None:
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * 2048)
    disk = FakeDisk({str(big.resolve())}, delay=0.5)
    fetcher = _fetcher(disk)
    try:
        assert fetcher.materialize_file(str(big), max_bytes=1024)["skipped_reason"] == "too_large"
        timed = fetcher.materialize_file(str(big), timeout=0.05)
        assert timed["skipped_reason"] == "timeout" and timed["ok"] is False
    finally:
        fetcher.close()


def test_glob_and_type_filters_follow_ripgrep_rules() -> None:
    assert icloud.matches_filter("a/b.tex", "b.tex", file_type="tex")
    assert not icloud.matches_filter("a/b.py", "b.py", file_type="tex")
    assert icloud.matches_filter("docs/x.md", "x.md", glob_pattern="{*.md,*.txt}")
    assert not icloud.matches_filter("docs/x.log", "x.log", glob_pattern="!*.log")
    assert icloud.matches_filter("src/deep/a.py", "a.py", glob_pattern="src/**/*.py")
    assert not icloud.matches_filter("src/deep/a.py", "a.py", glob_pattern="src/*.py")


def test_sensitive_paths_use_basename_rules() -> None:
    assert icloud.is_sensitive_relative_path("project/.env")
    assert icloud.is_sensitive_relative_path("keys/id_ed25519")
    assert not icloud.is_sensitive_relative_path("keys/id_ed25519.pub")
    assert icloud.is_sensitive_relative_path("home/.ssh/config")
    assert icloud.is_sensitive_relative_path("a/b.nosync/c.txt")
    assert icloud.is_sensitive_relative_path("x/oauth_token.json")
    assert icloud.is_sensitive_relative_path("x/client_secret.txt")
    assert not icloud.is_sensitive_relative_path("x/tokenizer.py")
    assert not icloud.is_sensitive_relative_path("x/token_counter.py")
    assert not icloud.is_sensitive_relative_path("docs/cookie_policy.md")
    assert not icloud.is_sensitive_relative_path("tokenizers/readme.md")


def test_exec_argv_wraps_with_process_policy_shell() -> None:
    wrapped = icloud.exec_argv(["latexmk", "-pdf", "main.tex"])
    assert wrapped[:4] == [sys.executable, "-I", "-S", "-c"]
    assert "setiopolicy_np(3,0,2)" in wrapped[4] and wrapped[5:] == ["latexmk", "-pdf", "main.tex"]


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS I/O policy API")
def test_real_thread_policy_is_scoped_to_download_threads() -> None:
    before = icloud.policy(icloud.IOPOL_PROCESS)
    fetcher = icloud.ICloudFetcher()
    try:
        report = fetcher.self_check()
        assert report["thread_policy"] == icloud.IOPOL_ON and report["ok"] is True
        assert icloud.policy(icloud.IOPOL_PROCESS) == before
        with concurrent.futures.ThreadPoolExecutor(1) as plain:
            assert plain.submit(icloud.policy, icloud.IOPOL_THREAD).result() != icloud.IOPOL_ON
        with pytest.raises(RuntimeError):
            icloud.fetch(__file__)   # the calling thread's policy is not on
    finally:
        fetcher.close()


def test_is_dataless_is_metadata_only(tmp_path: Path) -> None:
    item = tmp_path / "x.txt"
    item.write_text("x", encoding="utf-8")
    assert icloud.is_dataless(item) is False
    assert icloud.is_dataless(tmp_path / "missing") is False
    assert stat.S_ISREG(os.stat(item).st_mode)
