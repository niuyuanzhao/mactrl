"""Isolated tests for the Rime helper daemon: file IPC hardening, watch loop, CLI, LaunchAgent spec."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import re
import stat
import threading
import time

import pytest

import rime_rerank.rime_daemon as rime_daemon
from rime_rerank.rime_backends import DEFAULT_GATEWAY_URL, AXSettings
from rime_rerank.rime_daemon import (
    DEFAULT_REQUEST_PATH,
    DEFAULT_RESPONSE_PATH,
    MAX_RERANK_REQUEST_BYTES,
    KqueueWaker,
    main,
    process_rerank_file,
    rerank_service_spec,
    score_request,
    watch_rerank_loop,
)

OVERLAY = Path(__file__).resolve().parents[1] / "src" / "rime_rerank" / "rime_overlay"
ENV = "RIME_CONTEXT_RERANK_"


@pytest.fixture(autouse=True)
def _no_legacy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """main() reads RIME_CONTEXT_RERANK_* from os.environ by default; keep the caller's shell out."""
    for name in list(os.environ):
        if name.startswith(ENV):
            monkeypatch.delenv(name)


class _Backend:
    """Deterministic test backend: score = original position, optional generated text."""

    name = "test"

    def __init__(self, generated: str = "") -> None:
        self.last_generated = generated
        self.requests = []

    def score(self, request):
        self.requests.append(request)
        return [float(index) for index in range(len(request.candidates))]


def _request(**fields) -> str:
    base = {"request_id": "r1", "query_id": "q", "input": "ab", "context_before": "", "context_after": "",
            "preedit_variants": ["ab"], "candidates": ["x", "y"]}
    return json.dumps({**base, **fields}, ensure_ascii=False)


def test_process_rerank_file_publishes_compact_0600_response(tmp_path: Path) -> None:
    in_path, out_path = tmp_path / "req.json", tmp_path / "resp.json"
    in_path.write_text(_request(candidates=["first", "second", "third"]), encoding="utf-8")
    response = process_rerank_file(in_path, out_path, backend=_Backend("gen"))
    raw = out_path.read_bytes()
    assert raw.startswith(b'{"request_id":"r1","query_id":"') and not raw.endswith(b"\n")
    assert json.loads(raw) == response
    assert response["candidates"] == ["first", "second", "third"] and response["scores"] == [0.0, 1.0, 2.0]
    assert response["generated"] == "gen"
    assert stat.S_IMODE(out_path.stat().st_mode) == 0o600


def test_score_request_uses_ax_only_for_non_generative_backends(tmp_path: Path) -> None:
    probe = tmp_path / "probe"
    probe.write_text("#!/bin/sh\nprintf '%s' '{\"context_before\":\"AX before shurufa\",\"context_after\":\"AX after\","
                     "\"app_name\":\"Notes\",\"bundle_id\":\"com.example.notes\"}'\n", encoding="utf-8")
    probe.chmod(0o755)
    ax = AXSettings(binary=str(probe), timeout_s=5.0)
    raw = _request(input="shurufa", context_before="lua before", preedit_variants=["shurufa"])
    response = score_request(_Backend(), raw, ax=ax)
    assert response["ax_info"]["source"] == "ax" and response["scoring_context_before"] == "AX before"
    assert response["context_before"] == "lua before"  # the envelope echoes the Lua context

    generative = _Backend()
    generative.name = "gen:im-model"
    response = score_request(generative, raw, ax=ax)
    assert response["ax_info"] == {"source": "request"} and response["scoring_context_before"] == "lua before"


def test_score_request_folds_decorative_runs_and_flags_cleanup() -> None:
    backend = _Backend()
    response = score_request(backend, _request(context_before="text ──────── tail", context_after="ok"))
    assert response["scoring_context_before"] == "text ─ tail"
    assert response["ax_info"]["post_cleaned"] is True
    assert backend.requests[0].context_before == "text ─ tail"


def test_default_ipc_paths_are_the_resolved_lua_paths() -> None:
    literal = {}
    for name in ("generative_processor", "context_rerank_filter"):
        text = (OVERLAY / "lua" / f"{name}.lua").read_text(encoding="utf-8")
        literal[name] = (re.search(r'local request_path\s*=\s*"([^"]+)"', text).group(1),
                         re.search(r'local response_path\s*=\s*"([^"]+)"', text).group(1))
    assert literal["generative_processor"] == literal["context_rerank_filter"]
    request, response = literal["generative_processor"]
    assert os.path.realpath(request) == DEFAULT_REQUEST_PATH
    assert os.path.realpath(response) == DEFAULT_RESPONSE_PATH


def test_process_rerank_file_rejects_symlinks_parent_escapes_fifos_and_bad_paths(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real_in = real_dir / "real.json"
    real_in.write_text(json.dumps({"input": "a", "candidates": ["a"]}), encoding="utf-8")
    link_in = real_dir / "link.json"
    link_in.symlink_to(real_in)
    out_path = real_dir / "resp.json"

    reranker = _Backend()
    with pytest.raises(ValueError, match="symlink"):
        process_rerank_file(link_in, out_path, backend=reranker)
    assert not out_path.exists()

    # Parent directory symlink escape for both input and output must be rejected.
    escape_dir = tmp_path / "escape-target"
    escape_dir.mkdir()
    symlink_parent = tmp_path / "parent-link"
    symlink_parent.symlink_to(escape_dir)
    (escape_dir / "req.json").write_text(json.dumps({"input": "a", "candidates": ["a"]}), encoding="utf-8")
    with pytest.raises(ValueError, match="parent directory must not be a symlink"):
        process_rerank_file(symlink_parent / "req.json", out_path, backend=reranker)
    with pytest.raises(ValueError, match="parent directory must not be a symlink"):
        process_rerank_file(real_in, symlink_parent / "resp.json", backend=reranker)
    assert not (escape_dir / "resp.json").exists()

    # Empty/dot/root raw paths must be rejected BEFORE Path("") -> Path(".").
    for bad in ("", ".", "..", "/", "bad\x00path", str(real_dir) + "/"):
        with pytest.raises(ValueError):
            process_rerank_file(bad, out_path, backend=reranker)
        with pytest.raises(ValueError):
            process_rerank_file(real_in, bad, backend=reranker)

    # FIFO input and FIFO/directory output must be rejected without blocking.
    fifo_in = real_dir / "input.fifo"
    os.mkfifo(fifo_in)
    with pytest.raises(ValueError, match="regular file"):
        process_rerank_file(fifo_in, out_path, backend=reranker)
    assert not out_path.exists()

    fifo_out = real_dir / "output.fifo"
    os.mkfifo(fifo_out)
    with pytest.raises(ValueError, match="regular file"):
        process_rerank_file(real_in, fifo_out, backend=reranker)

    dir_out = real_dir / "output-dir"
    dir_out.mkdir()
    with pytest.raises(ValueError, match="regular file"):
        process_rerank_file(real_in, dir_out, backend=reranker)

    # Oversized input (> 256 KiB) must be rejected before JSON decode.
    big_in = real_dir / "oversized.json"
    big_in.write_bytes(b" " * (MAX_RERANK_REQUEST_BYTES + 1))
    with pytest.raises(ValueError, match="exceeds"):
        process_rerank_file(big_in, out_path, backend=reranker)
    assert not out_path.exists()

    # Symlink output path must also be rejected and leave its target untouched.
    target_out = real_dir / "target.json"
    target_out.write_text("do-not-overwrite", encoding="utf-8")
    link_out = real_dir / "out-link.json"
    link_out.symlink_to(target_out)
    with pytest.raises(ValueError, match="symlink"):
        process_rerank_file(real_in, link_out, backend=reranker)
    assert target_out.read_text(encoding="utf-8") == "do-not-overwrite"

    # Symlink lockfile must also be rejected via O_NOFOLLOW.
    sym_lock = real_dir / ".guarded.json.lock"
    sym_lock.symlink_to(target_out)
    with pytest.raises(ValueError, match="symlink"):
        process_rerank_file(real_in, real_dir / "guarded.json", backend=reranker)
    assert target_out.read_text(encoding="utf-8") == "do-not-overwrite"


def test_input_signature_returns_five_tuple(tmp_path: Path) -> None:
    in_path = tmp_path / "sig.in"
    in_path.write_text("{}", encoding="utf-8")
    sig = rime_daemon._input_signature(in_path)
    assert sig is not None
    assert len(sig) == 5
    st = os.lstat(in_path)
    assert sig == (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def test_watch_rerank_loop_processes_on_change_and_handles_missing_and_invalid(tmp_path: Path) -> None:
    in_path, out_path = tmp_path / "watch.in", tmp_path / "watch.out"
    sleeps: list[float] = []

    def step_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 1:
            in_path.write_text(_request(candidates=["a", "b"]), encoding="utf-8")
        elif len(sleeps) == 3:
            in_path.write_text("{corrupt", encoding="utf-8")
        elif len(sleeps) == 4:
            in_path.write_text(_request(candidates=["x", "y", "z"]), encoding="utf-8")

    summary = watch_rerank_loop(in_path, out_path, backend=_Backend(), poll_interval_s=0.01, max_iterations=5,
                                sleep_fn=step_sleep)
    assert (summary["iterations"], summary["processed"], summary["errors"]) == (5, 2, 1)
    assert summary["last_response"]["candidates"] == ["x", "y", "z"]
    assert len(sleeps) == 4
    assert json.loads(out_path.read_text(encoding="utf-8"))["scores"] == [0.0, 1.0, 2.0]


def test_watch_rerank_loop_survives_transient_oserrors_and_resets_on_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    in_path, out_path = tmp_path / "watch.in", tmp_path / "watch.out"
    in_path.write_text(_request(), encoding="utf-8")
    real_sig, real_read = rime_daemon._input_signature, rime_daemon._read_bounded_regular_file
    calls = {"sig": 0, "read": 0}

    def flaky_sig(path):
        calls["sig"] += 1
        if calls["sig"] == 1:
            raise OSError(errno.EACCES, "temporary permission denied", "/secret/path")
        return real_sig(path)

    def flaky_read(path, **kwargs):
        # The loop reads, scores and publishes itself, so the transient failure sits on the read.
        calls["read"] += 1
        if calls["read"] == 1:
            raise OSError(errno.EAGAIN, "transient busy")
        return real_read(path, **kwargs)

    monkeypatch.setattr(rime_daemon, "_input_signature", flaky_sig)
    monkeypatch.setattr(rime_daemon, "_read_bounded_regular_file", flaky_read)
    saved = in_path.read_bytes()
    sleeps: list[float] = []

    def step_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 3:
            in_path.unlink()
        elif len(sleeps) == 4:
            in_path.write_bytes(saved)

    summary = watch_rerank_loop(in_path, out_path, backend=_Backend(), poll_interval_s=0.01, max_iterations=5,
                                sleep_fn=step_sleep)
    assert (summary["iterations"], summary["errors"], summary["processed"]) == (5, 2, 2)
    assert "/secret/path" not in summary["last_error"]


def _replace(path: Path, text: str) -> None:
    """Publish a new request version the way generative_processor.lua does: write a temp file, rename it."""
    staged = path.with_name(path.name + ".tmp")
    staged.write_text(text, encoding="utf-8")
    os.replace(staged, path)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory write permission")
def test_watch_rerank_loop_scores_a_version_once_when_the_response_write_fails(tmp_path: Path) -> None:
    in_dir, out_dir = tmp_path / "in", tmp_path / "read-only"
    in_dir.mkdir()
    out_dir.mkdir()
    in_path, out_path = in_dir / "watch.in", out_dir / "watch.out"
    _replace(in_path, _request(request_id="r1"))
    backend = _Backend()
    sleeps: list[float] = []

    def step_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 3:
            _replace(in_path, _request(request_id="r2"))

    out_dir.chmod(0o555)  # like a root-owned /private/tmp/rime_context_rerank.out: every publish fails
    try:
        summary = watch_rerank_loop(in_path, out_path, backend=backend, poll_interval_s=0.01, max_iterations=6,
                                    sleep_fn=step_sleep)
    finally:
        out_dir.chmod(0o755)
    # Three ticks saw r1 and three saw r2, yet each version reached the backend exactly once.
    assert [request.request_id for request in backend.requests] == ["r1", "r2"]
    assert (summary["iterations"], summary["processed"], summary["errors"]) == (6, 0, 2)
    assert summary["last_error"] == "PermissionError(EACCES)" and summary["last_response"] is None
    assert not out_path.exists()


@pytest.mark.parametrize("lands", ["before-open", "after-read"])
def test_watch_rerank_loop_rereads_a_version_replaced_during_the_read(
    lands: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    in_path, out_path = tmp_path / "watch.in", tmp_path / "watch.out"
    _replace(in_path, _request(request_id="r1"))
    real_read = rime_daemon._read_bounded_regular_file
    reads: list[bytes] = []

    def racing_read(path, **kwargs):
        # r2 lands after the metadata check saw r1: before the open (the read returns r2's bytes,
        # which must not be credited to r1 and scored again) or after the read (r1's stale bytes).
        if lands == "before-open" and not reads:
            _replace(in_path, _request(request_id="r2"))
        data = real_read(path, **kwargs)
        reads.append(data)
        if lands == "after-read" and len(reads) == 1:
            _replace(in_path, _request(request_id="r2"))
        return data

    monkeypatch.setattr(rime_daemon, "_read_bounded_regular_file", racing_read)
    backend = _Backend()
    summary = watch_rerank_loop(in_path, out_path, backend=backend, poll_interval_s=0.01, max_iterations=3,
                                sleep_fn=lambda _seconds: None)
    # The torn read is dropped rather than credited to r1's signature; r2 is read again and scored once.
    assert [request.request_id for request in backend.requests] == ["r2"]
    assert len(reads) == 2
    assert (summary["processed"], summary["errors"]) == (1, 0)
    assert json.loads(out_path.read_text(encoding="utf-8"))["request_id"] == "r2"


def test_kqueue_waker_wakes_on_atomic_rename_and_in_place_rewrite(tmp_path: Path) -> None:
    in_path = tmp_path / "rime.in"
    with KqueueWaker(in_path) as waker:
        def rename_later() -> None:
            time.sleep(0.1)
            staged = tmp_path / "rime.in.tmp"
            staged.write_text(_request(), encoding="utf-8")
            os.rename(staged, in_path)

        thread = threading.Thread(target=rename_later)
        start = time.monotonic()
        thread.start()
        waker.wait(5.0)
        assert time.monotonic() - start < 2.0
        thread.join()

        waker.wait(0.01)  # arm the new inode and drain pending events
        def rewrite_later() -> None:
            time.sleep(0.1)
            with open(in_path, "w", encoding="utf-8") as handle:
                handle.write(_request(input="abc"))

        thread = threading.Thread(target=rewrite_later)
        start = time.monotonic()
        thread.start()
        waker.wait(5.0)
        assert time.monotonic() - start < 2.0
        thread.join()

        time.sleep(0.05)
        waker.wait(0)  # drain events queued after the first wake-up
        start = time.monotonic()
        waker.wait(0.05)
        assert time.monotonic() - start >= 0.04  # no event: the timeout bounds the wait


def test_kqueue_waker_rejects_symlinked_parent(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    with pytest.raises(ValueError, match="symlink"):
        KqueueWaker(tmp_path / "link" / "rime.in")


def test_cli_main_once_watch_errors_and_keyboard_interrupt(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    in_path, out_path = tmp_path / "cli.in", tmp_path / "cli.out"
    in_path.write_text(_request(candidates=["输入法", "书"]), encoding="utf-8")
    base = ["--input", str(in_path), "--output", str(out_path), "--backend", "deterministic"]

    assert main([*base, "--once", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["candidates"] == ["输入法", "书"]

    assert main([*base, "--watch", "--poll-interval", "0.001", "--max-iterations", "1", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert (payload["processed"], payload["errors"]) == (1, 0)

    assert main(["--input", "", "--output", str(out_path), "--once", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "error"
    assert main([*base[:4], "--backend", "bogus", "--once", "--json"]) == 1
    assert "Unknown rerank backend" in json.loads(capsys.readouterr().out)["message"]
    assert main([*base[:4], "--gateway-url", "http://10.0.0.1:9223", "--once", "--json"]) == 1
    assert "loopback" in json.loads(capsys.readouterr().out)["message"]

    def interrupt_loop(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(rime_daemon, "watch_rerank_loop", interrupt_loop)
    assert main([*base, "--watch", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"errors": 0, "status": "interrupted"}


def _record_cli(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Replace backend construction and the one-shot request with recorders of the resolved settings."""
    calls: dict = {}

    def fake_backend(name, *, gateway_url):
        calls["backend"] = (name, gateway_url)
        return _Backend()

    def fake_process(input_path, output_path, *, backend, ax, verbose):
        calls["process"] = {"input": input_path, "output": output_path, "ax": ax, "verbose": verbose}
        return {"generated": ""}

    monkeypatch.setattr(rime_daemon, "backend_by_name", fake_backend)
    monkeypatch.setattr(rime_daemon, "process_rerank_file", fake_process)
    return calls


def test_cli_main_reads_legacy_env_as_defaults_and_explicit_flags_win(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls = _record_cli(monkeypatch)
    environ = {f"{ENV}IN": "/env/req.in", f"{ENV}OUT": "/env/resp.out", f"{ENV}BACKEND": "gen:env-route",
               f"{ENV}AX_BIN": "/env/context-probe", f"{ENV}AX_TIMEOUT_MS": "350", f"{ENV}AX_MAX_CHARS": "12",
               f"{ENV}VERBOSE": "1"}

    assert main(["--json"], environ=environ) == 0
    assert calls["backend"] == ("gen:env-route", DEFAULT_GATEWAY_URL)
    assert calls["process"] == {"input": "/env/req.in", "output": "/env/resp.out",
                                "ax": AXSettings("/env/context-probe", 0.35, 12), "verbose": True}

    assert main(["--input", "/flag/req.in", "--output", "/flag/resp.out", "--backend", "deterministic",
                 "--ax-binary", "", "--ax-timeout-ms", "50", "--ax-max-chars", "7", "--no-verbose", "--json"],
                environ=environ) == 0
    assert calls["backend"][0] == "deterministic"
    assert calls["process"] == {"input": "/flag/req.in", "output": "/flag/resp.out",
                                "ax": AXSettings(None, 0.05, 7), "verbose": False}

    # Legacy rerank.cli spellings: --request/--response, and --ax-timeout in seconds.
    assert main(["--request", "/legacy/req.in", "--response", "/legacy/resp.out", "--ax-timeout", "0.25", "--json"],
                environ=environ) == 0
    assert calls["process"] == {"input": "/legacy/req.in", "output": "/legacy/resp.out",
                                "ax": AXSettings("/env/context-probe", 0.25, 12), "verbose": True}

    # Empty counts as unset (run-helper.sh's ${VAR:-default}), so the built-in defaults apply.
    assert main(["--json"], environ={name: "" for name in environ}) == 0
    assert calls["backend"] == (rime_daemon.DEFAULT_BACKEND, DEFAULT_GATEWAY_URL)
    assert calls["process"] == {"input": DEFAULT_REQUEST_PATH, "output": DEFAULT_RESPONSE_PATH,
                                "ax": AXSettings(), "verbose": False}

    monkeypatch.setenv(f"{ENV}IN", "/os-environ/req.in")  # environ defaults to os.environ
    assert main(["--json"]) == 0
    assert calls["process"]["input"] == "/os-environ/req.in"
    capsys.readouterr()


@pytest.mark.parametrize(("suffix", "value"), [
    ("AX_TIMEOUT_MS", "abc"), ("AX_TIMEOUT_MS", "-5"), ("AX_TIMEOUT_MS", "nan"), ("AX_TIMEOUT_MS", "inf"),
    ("AX_MAX_CHARS", "1.5"), ("AX_MAX_CHARS", "0"), ("AX_MAX_CHARS", "１２"), ("VERBOSE", "maybe"),
])
def test_cli_main_rejects_a_bad_legacy_env_value_with_a_usage_error(
    suffix: str, value: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls = _record_cli(monkeypatch)
    with pytest.raises(SystemExit) as exit_info:
        main(["--json"], environ={f"{ENV}{suffix}": value})
    assert exit_info.value.code == 2
    err = capsys.readouterr().err
    assert f"error: {ENV}{suffix} must be" in err and repr(value) in err and "Traceback" not in err
    assert calls == {}  # nothing was constructed or read


def test_cli_main_flags_shadow_bad_env_and_share_its_strict_parsers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls = _record_cli(monkeypatch)
    bad = {f"{ENV}AX_TIMEOUT_MS": "abc", f"{ENV}AX_MAX_CHARS": "x", f"{ENV}VERBOSE": "maybe"}
    assert main(["--ax-timeout-ms", "100", "--ax-max-chars", "5", "--verbose", "--json"], environ=bad) == 0
    assert calls["process"]["ax"] == AXSettings(None, 0.1, 5) and calls["process"]["verbose"] is True
    for argv in (["--ax-timeout-ms", "nan"], ["--ax-timeout", "0"], ["--ax-max-chars", "-3"],
                 ["--ax-timeout", "1", "--ax-timeout-ms", "100"]):
        with pytest.raises(SystemExit) as exit_info:
            main(argv, environ={})
        assert exit_info.value.code == 2
    def watch(*args, **kwargs):
        calls["poll_interval"] = kwargs["poll_interval_s"]
        return {"errors": 0}

    monkeypatch.delattr(rime_daemon.select, "kqueue", raising=False)
    monkeypatch.setattr(rime_daemon, "watch_rerank_loop", watch)
    assert main(["--watch", "--interval", "0.2"], environ={}) == 0
    assert calls["poll_interval"] == 0.2
    capsys.readouterr()


def test_cli_main_watch_answers_the_env_request_path(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    in_path, out_path = tmp_path / "env.in", tmp_path / "env.out"
    in_path.write_text(_request(candidates=["a", "b"]), encoding="utf-8")
    environ = {f"{ENV}IN": str(in_path), f"{ENV}OUT": str(out_path), f"{ENV}BACKEND": "deterministic"}
    assert main(["--watch", "--interval", "0.001", "--max-iterations", "1", "--json"], environ=environ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert (payload["processed"], payload["errors"]) == (1, 0)
    assert json.loads(out_path.read_text(encoding="utf-8"))["candidates"] == ["a", "b"]


def test_rerank_service_spec_anchors_the_helper() -> None:
    spec = rerank_service_spec(
        label="org.macos-platform.rime-rerank", anchor="/opt/homebrew/bin/tcc-anchor",
        python="/opt/homebrew/opt/macos-platform/libexec/bin/python",
        input_path=DEFAULT_REQUEST_PATH, output_path=DEFAULT_RESPONSE_PATH, backend="gen:im-model",
        gateway_url="http://127.0.0.1:9223", log_path="/var/tmp/rime/helper.log",
    )
    assert spec.program_arguments[:6] == [
        "/opt/homebrew/bin/tcc-anchor", "--", "/opt/homebrew/opt/macos-platform/libexec/bin/python", "-m",
        "rime_rerank.rime_daemon", "--watch"]
    assert spec.program_arguments[-1] == "--verbose"
    assert (spec.run_at_load, spec.keep_alive, spec.process_type) == (True, True, "Interactive")
    assert {"HOME", "LANG", "PATH"} <= set(spec.environment_variables)
    assert spec.stdout_path == spec.stderr_path == "/var/tmp/rime/helper.log"
    with pytest.raises(ValueError, match="absolute"):
        rerank_service_spec(label="org.example.x", anchor="tcc-anchor", python="/p", input_path="/i",
                            output_path="/o", backend="deterministic", gateway_url="http://127.0.0.1:1",
                            log_path="/l")


def test_tmp_symlink_parent_is_normalized_while_leaf_and_user_dir_symlinks_remain_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Simulate /tmp -> real_tmp symlink normalization without touching the host /tmp directory.
    real_tmp = tmp_path / "private_tmp"
    real_tmp.mkdir()
    real_sub = real_tmp / "sub"
    real_sub.mkdir()
    in_real = real_sub / "req.in"
    out_real = real_sub / "resp.out"
    in_real.write_text(_request(candidates=["甲", "乙"]), encoding="utf-8")

    real_realpath = os.path.realpath
    monkeypatch.setattr(
        rime_daemon.os.path,
        "realpath",
        lambda p: str(real_tmp) if p == "/tmp" else real_realpath(p),
    )

    resp = process_rerank_file("/tmp/sub/req.in", "/tmp/sub/resp.out", backend=_Backend("甲"))
    assert resp["generated"] == "甲"
    assert json.loads(out_real.read_text(encoding="utf-8"))["candidates"] == ["甲", "乙"]
    assert rime_daemon._input_signature("/tmp/sub/req.in") is not None

    # A leaf symlink inside /tmp/sub is still rejected via O_NOFOLLOW.
    leaf_link = real_sub / "leaf-link.in"
    leaf_link.symlink_to(in_real)
    with pytest.raises(ValueError, match="symlink"):
        process_rerank_file("/tmp/sub/leaf-link.in", "/tmp/sub/resp2.out", backend=_Backend())

    # A deeper symlinked directory under /tmp is still rejected via O_NOFOLLOW.
    dir_link = real_tmp / "dir-link"
    dir_link.symlink_to(real_sub)
    with pytest.raises(ValueError, match="symlink"):
        process_rerank_file("/tmp/dir-link/req.in", "/tmp/sub/resp3.out", backend=_Backend())

