"""Re-audit fixes: tmux inertness without --use-tmux, phone origins, legacy errors/strings, titles,
document converters, static/gzip, WS 4403 and terminal presence wiring."""

from __future__ import annotations

import asyncio
import gzip
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

from tornado.httpclient import AsyncHTTPClient, HTTPClientError, HTTPRequest
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
from tornado.websocket import websocket_connect

from mpcore.process import ProcessResult
from mpworkspace import __main__ as main_mod
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig
from mpworkspace.files import FileService
from mpworkspace.origins import allowed_origins, tailnet_dns_name
from mpworkspace.session_titles import effective_title, head_cwd, tail_title_pair
from mpworkspace.terminal import TerminalService
from mpworkspace.tmux_ops import TmuxWorkspaceOps

_SID = "12345678-1234-1234-1234-123456789abc"


def _ok(argv, stdout: bytes = b"") -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=0, stdout=stdout, stderr=b"", timed_out=False, duration_ms=0.0)


def _config(tmp_path: Path, **kwargs) -> WorkspaceConfig:
    (tmp_path / "docs").mkdir(exist_ok=True)
    return WorkspaceConfig(docs_root=tmp_path / "docs", state_dir=tmp_path / "state", cache_dir=tmp_path / "cache",
                           **kwargs)


class _Reset(TerminalService):
    def __init__(self, config) -> None:
        super().__init__(config)
        self.resets: list[str] = []

    def reset(self, channel) -> None:
        self.resets.append(channel)


def test_without_use_tmux_every_tmux_route_is_inert_and_never_touches_a_socket(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    config = _config(tmp_path, claude_select=sys.executable)
    assert config.tmux_socket == "claude" and config.use_tmux is False
    terminal = _Reset(config)
    ops = TmuxWorkspaceOps(config, terminal, runner=lambda argv: (calls.append(list(argv)), _ok(argv))[1],
                           input_runner=lambda argv, data: (calls.append(list(argv)), _ok(argv))[1])
    (config.docs_root / "proj").mkdir()
    assert ops.reset_systerm() == {"ok": True} and terminal.resets == ["sys"]
    assert ops.select_window(1)[1]["ok"] is False
    assert ops.open_menu()[1]["ok"] is False
    assert ops.open_session("proj")[1]["ok"] is False
    assert ops.open_session("proj", _SID, resume=True)[1]["ok"] is False
    assert ops.refit_clients() == (200, {"ok": True, "repainted": False, "why": "没有 tmux 客户端"})
    assert ops.list_windows()[1]["ok"] is False
    assert ops.tmux_paste(os.getpid(), "text") is False
    assert ops.pane_fields(os.getpid(), "#{@sid}") == [""]
    assert [c for c in calls if c and "tmux" in c[0]] == [], "no tmux command may run without --use-tmux"
    # Negative control: the same ops with tmux enabled do run tmux.
    enabled = TmuxWorkspaceOps(config.model_copy(update={"use_tmux": True}), terminal,
                               runner=lambda argv: (calls.append(list(argv)), _ok(argv))[1])
    enabled.reset_systerm()
    assert calls[-1][-3:] == ["kill-session", "-t", "=shell"]


def test_phone_origins_come_from_the_tailscale_identity_not_host_headers(tmp_path: Path) -> None:
    test_dns_name = "mac.example-tailnet.invalid"
    status = json.dumps({"Self": {"DNSName": f"{test_dns_name}."}}).encode()
    name = tailnet_dns_name(tailscale_bin="/fake/tailscale", runner=lambda argv: _ok(argv, status))
    assert name == test_dns_name
    config = _config(tmp_path, allowed_origins={"https://configured.example.invalid"}, public_port=8850)
    origins = allowed_origins(config, dns_name=name)
    for port in (8850, 8851, 8852, 8856, 8857, 8858, 8862):
        assert f"https://{test_dns_name}:{port}" in origins
        assert f"http://127.0.0.1:{port}" in origins
    assert f"https://{test_dns_name}" in origins
    assert "https://configured.example.invalid" in origins
    assert allowed_origins(config, dns_name=None, tailscale_ips=None) == frozenset(
        {"https://configured.example.invalid"} | {f"http://{h}:{p}" for h in ("127.0.0.1", "localhost", "[::1]")
                                                  for p in (8850, 8851, 8852, 8856, 8857, 8858, 8862)})
    assert tailnet_dns_name(tailscale_bin="/fake/tailscale",
                            runner=lambda argv: ProcessResult(argv=list(argv), returncode=1, stdout=b"", stderr=b"",
                                                              timed_out=False, duration_ms=0.0)) is None


def test_titles_prefer_custom_then_job_name_then_ai_title(tmp_path: Path) -> None:
    claude = tmp_path / "claude"
    transcript = claude / "projects" / "-p" / f"{_SID}.jsonl"
    transcript.parent.mkdir(parents=True)
    filler = json.dumps({"type": "assistant", "text": "x" * 1000}) + "\n"
    transcript.write_text(json.dumps({"aiTitle": "AI name"}) + "\n" + filler * 600, encoding="utf-8")
    jobs = claude / "jobs"
    assert tail_title_pair(transcript) == ("AI name", False), "found beyond the first 256 KiB window"
    assert effective_title(transcript, None, jobs) == "AI name"
    (jobs / _SID[:8]).mkdir(parents=True)
    (jobs / _SID[:8] / "state.json").write_text(json.dumps({"sessionId": _SID, "name": "Job name"}))
    assert effective_title(transcript, None, jobs) == "Job name"
    with open(transcript, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"customTitle": "Manual name"}) + "\n")
    assert effective_title(transcript, None, jobs) == "Manual name"
    (jobs / _SID[:8] / "state.json").write_text(json.dumps({"sessionId": _SID, "name": "Interrupted coding session"}))
    os.utime(transcript, None)


def test_head_cwd_caches_results_and_misses_by_scan_budget_and_stamp(tmp_path: Path, monkeypatch) -> None:
    transcript = tmp_path / "session.jsonl"
    transcript.write_bytes(b'{"cwd":"relative"}\n{"cwd":"/initial"}\n')
    opened = []
    real_open = Path.open

    def record_open(path, *args, **kwargs):
        if path == transcript:
            opened.append(path)
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", record_open)
        for opts, expected in (
            ({}, "/initial"), ({"max_lines": 1}, None), ({"max_bytes": 5}, None),
            ({"max_line_bytes": 10}, None), ({"require_abs": False}, "relative"),
        ):
            assert head_cwd(transcript, **opts) == expected
            assert head_cwd(transcript, **opts) == expected
    assert len(opened) == 5

    info = transcript.stat()
    transcript.write_bytes(b'{"cwd":"relative"}\n{"cwd":"/updated"}\n')
    os.utime(transcript, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
    assert transcript.stat().st_size == info.st_size
    assert head_cwd(transcript) == "/updated"
    info = transcript.stat()
    transcript.write_bytes(b'{"cwd":"/larger-transcript-cwd-example"}\n')
    os.utime(transcript, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert transcript.stat().st_size != info.st_size
    assert head_cwd(transcript) == "/larger-transcript-cwd-example"


def test_document_converters_errors_and_crlf_text(tmp_path: Path) -> None:
    class _PreviewError(Exception):
        def __init__(self, status: int, reason: str) -> None:
            super().__init__(reason)
            self.status, self.reason = status, reason

    def epub(_path):
        raise _PreviewError(415, "EPUB 解析失败：BadZipFile\n")

    config = _config(tmp_path)
    service = FileService(config, preview_converters={".epub": epub})
    book = config.docs_root / "book.epub"
    book.write_bytes(b"not a zip")
    plan = service.delivery_plan(book, False)
    assert plan["status"] == 415 and plan["body"].decode() == "EPUB 解析失败：BadZipFile\n"
    notes = config.docs_root / "notes.txt"
    notes.write_bytes(b"a\r\nb\rc\n")
    assert service.delivery_plan(notes, False)["body"] == b"a\nb\nc\n"
    documents = SimpleNamespace(name="documents", file_materializer=lambda p: None,
                                preview_converters=lambda cfg: {".epub": epub}, routes=lambda c: [], close=lambda: None)
    app = create_workspace_app(config, bundles=[documents])
    try:
        files = app.settings["workspace_files"]
        assert files._materializer is documents.file_materializer and ".epub" in files._converters
    finally:
        close_workspace_app(app)


def test_legacy_error_bodies_login_page_static_gzip_and_ws_4403(tmp_path: Path) -> None:
    static = tmp_path / "static"
    (static / "vendor").mkdir(parents=True)
    (static / "index.html").write_text("<html><head></head><body></body></html>")
    (static / "vendor" / "pdf.mjs").write_text("export {};")
    (static / "app.js").write_text("console.log('x');" * 400)
    (static / "notes.txt").write_text("0123456789")

    async def run() -> None:
        sockets = bind_sockets(0, address="127.0.0.1")
        base = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
        config = _config(tmp_path, static_dir=static, allowed_origins={base})
        app = create_workspace_app(config)
        server = HTTPServer(app)
        server.add_sockets(sockets)
        client = AsyncHTTPClient(force_instance=True)
        try:
            missing = await client.fetch(base + "/nope", raise_error=False)
            assert (missing.code, missing.body) == (404, b"404\n")
            login = await client.fetch(base + "/login", headers={"Cookie": "workspace_signedout=1"}, raise_error=False)
            assert "<title>工作台 · 登录</title>" in login.body.decode() and 'lang="zh-CN"' in login.body.decode()
            landing = (await client.fetch(base + "/")).body.decode()
            assert 'window.__ASSET_URLS={"pdf.mjs": "/static/vendor/pdf.mjs?v=' in landing
            raw = await client.fetch(HTTPRequest(base + "/static/app.js", headers={"Accept-Encoding": "gzip"},
                                                 decompress_response=False))
            assert raw.headers.get("Content-Encoding") == "gzip" and gzip.decompress(raw.body).startswith(b"console")
            ranged = await client.fetch(base + "/static/notes.txt", headers={"Range": "bytes=2-4"}, raise_error=False)
            assert (ranged.code, ranged.body, ranged.headers["Content-Range"]) == (206, b"234", "bytes 2-4/10")
            sse_headers: list[str] = []
            try:
                await client.fetch(HTTPRequest(base + "/api/read/watch", headers={"Accept-Encoding": "gzip"},
                                               decompress_response=False, request_timeout=1,
                                               header_callback=sse_headers.append,
                                               streaming_callback=lambda chunk: None))
            except HTTPClientError:
                pass  # the stream never ends; only its headers matter here
            assert any(h.lower().startswith("content-type: text/event-stream") for h in sse_headers)
            assert not any(h.lower().startswith("content-encoding") for h in sse_headers), "SSE is never compressed"
            for origin in (None, "https://evil.example.invalid"):
                headers = {} if origin is None else {"Origin": origin}
                sock = await websocket_connect(HTTPRequest(base.replace("http", "ws") + "/ws", headers=headers))
                assert await asyncio.wait_for(sock.read_message(), 5) is None and sock.close_code == 4403
                sock.close()
            new = await client.fetch(base + "/api/sessions/new", method="PUT", body=b"{}", raise_error=False)
            assert (new.code, json.loads(new.body)) == (405, {"ok": False, "why": "method_not_allowed"})
        finally:
            client.close()
            server.stop()
            await asyncio.wait_for(server.close_all_connections(), 5)
            close_workspace_app(app)

    asyncio.run(run())


def test_terminal_presence_reports_live_main_socket_entrances() -> None:
    seen: list = []
    notifications = SimpleNamespace(desktop=object(), set_terminal_presence=seen.append)
    sockets = {"a": SimpleNamespace(channel="main", entrance="serve"),
               "b": SimpleNamespace(channel="sys", entrance="local")}
    assert main_mod.wire_terminal_presence({"notifications": notifications}, sockets) is True
    assert seen[0]() == ["serve"]
    sockets["c"] = SimpleNamespace(channel="main", entrance="local")
    assert seen[0]() == ["serve", "local"], "the provider reads live sockets, not a snapshot"
    assert main_mod.wire_terminal_presence({"notifications": SimpleNamespace(desktop=None,
                                            set_terminal_presence=seen.append)}, sockets) is False
    assert main_mod.wire_terminal_presence({}, sockets) is False
    from mpnotifications.bundle import NotificationsBundle

    assert callable(getattr(NotificationsBundle, "set_terminal_presence", None))


def test_cross_socket_pane_lookup_and_paste_find_client_on_other_socket(tmp_path: Path) -> None:
    """Item 11: paste and pane lookup scan the user's tmux socket dir by process kinship, not only -L."""
    sock_dir = tmp_path / f"tmux-{os.getuid()}"
    sock_dir.mkdir()
    other_sock = sock_dir / "other-sock"
    other_sock.write_text("")
    for name in ("mp-test-old", "mp-ws-probe-old", "mp-test-configured"):
        (sock_dir / name).touch()
    config = _config(tmp_path, tmux_socket="mp-test-configured", use_tmux=True)
    seen_paste: list[tuple[list[str], bytes]] = []
    seen_cmds: list[list[str]] = []

    def runner(argv):
        cmd = list(argv)
        seen_cmds.append(cmd)
        if cmd[0] == "/bin/ps":
            return _ok(cmd, f"100 1\n101 100\n".encode())
        if "list-clients" in cmd:
            if "-S" in cmd and str(other_sock) in cmd:
                values = {"#{client_pid}": "101", "#{pane_id}": "%7", "#{@sid}": "sid-from-other",
                          "#{@proj}": ""}
                return _ok(cmd, ("\t".join(values[field] for field in cmd[-1].split("\t")) + "\n").encode())
            return _ok(cmd, b"")
        return _ok(cmd)

    ops = TmuxWorkspaceOps(config, TerminalService(config), runner=runner,
                           input_runner=lambda argv, data: (seen_paste.append((list(argv), data)), _ok(argv))[1],
                           tmux_tmpdir=tmp_path)
    assert ops.client_target(100) == (("-S", str(other_sock)), "%7")
    assert seen_cmds[1:] == [
        ["tmux", "-L", "mp-test-configured", "list-clients", "-F", "#{client_pid}\t#{pane_id}"],
        ["tmux", "-S", str(other_sock), "list-clients", "-F", "#{client_pid}\t#{pane_id}"],
    ]
    seen_cmds.clear()
    assert ops.pane_fields(100, "#{@sid}", "#{@proj}") == ["sid-from-other", ""]
    assert seen_cmds == [["tmux", "-S", str(other_sock), "list-clients", "-F",
                          "#{client_pid}\t#{pane_id}\t#{@sid}\t#{@proj}"]]
    assert ops.tmux_paste(100, "line1\nline2") is True
    assert seen_paste[0][0][:3] == ["tmux", "-S", str(other_sock)] and seen_paste[0][1] == b"line1\nline2"
    assert any(c[:3] == ["tmux", "-S", str(other_sock)] and "paste-buffer" in c and "-p" in c for c in seen_cmds)


def test_session_file_rechecks_unique_path_when_positive_and_negative_entries_expire(tmp_path: Path, monkeypatch) -> None:
    from mpworkspace import tmux_ops

    config = _config(tmp_path, sessions_root=tmp_path / "projects")
    ops = TmuxWorkspaceOps(config, TerminalService(config))
    first = config.sessions_root / "first" / f"{_SID}.jsonl"
    second = config.sessions_root / "second" / first.name
    for path in (first, second):
        path.parent.mkdir(parents=True)
    first.touch()
    now = 100.0
    monkeypatch.setattr(tmux_ops, "time", SimpleNamespace(monotonic=lambda: now))

    assert ops.session_file(_SID) == first
    second.touch()
    now = 159.0
    assert ops.session_file(_SID) == first
    now = 160.0
    assert ops.session_file(_SID) is None
    first.unlink()
    now = 169.0
    assert ops.session_file(_SID) is None
    now = 170.0
    assert ops.session_file(_SID) == second


def test_mutating_request_with_allowed_origin_and_no_fetch_metadata_is_admitted(tmp_path: Path) -> None:
    """Item 14: legacy Safari fallback (allowed Origin, absent Sec-Fetch-Site) passes; foreign Origin 403s."""
    async def run() -> None:
        sockets = bind_sockets(0, address="127.0.0.1")
        base = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
        config = _config(tmp_path, allowed_origins={base})
        app = create_workspace_app(config)
        server = HTTPServer(app)
        server.add_sockets(sockets)
        client = AsyncHTTPClient(force_instance=True)
        try:
            ok = await client.fetch(HTTPRequest(base + "/api/diag/exit", method="POST", body=b'{"kind":"x"}',
                                                headers={"Content-Type": "application/json", "Origin": base}),
                                    raise_error=False)
            assert ok.code == 200
            for bad in ("https://evil.example.invalid", "null"):
                denied = await client.fetch(HTTPRequest(base + "/api/diag/exit", method="POST", body=b'{"kind":"x"}',
                                                        headers={"Content-Type": "application/json", "Origin": bad}),
                                            raise_error=False)
                assert (denied.code, denied.body) == (403, b"403\n"), bad
        finally:
            client.close()
            server.stop()
            await asyncio.wait_for(server.close_all_connections(), 5)
            close_workspace_app(app)

    asyncio.run(run())


def test_file_delivery_rejects_symlinks_and_fifos_without_blocking(tmp_path: Path) -> None:
    """delivery_plan and _FileHandler._open_regular refuse symlinks and FIFOs immediately (no hang)."""
    import pytest
    from mpworkspace.file_routes import _FileHandler
    from mpworkspace.files import FileService

    config = _config(tmp_path)
    service = FileService(config)
    real_txt = config.docs_root / "real.txt"
    real_txt.write_text("hello\n", encoding="utf-8")
    link_txt = config.docs_root / "link.txt"
    link_txt.symlink_to(real_txt)
    fifo_txt = config.docs_root / "pipe.txt"
    os.mkfifo(fifo_txt)
    try:
        with pytest.raises(PermissionError):
            service.delivery_plan(link_txt, False)
        with pytest.raises(PermissionError):
            service.delivery_plan(fifo_txt, False)
        with pytest.raises((PermissionError, OSError)):
            _FileHandler._open_regular(link_txt)
        with pytest.raises(PermissionError):
            _FileHandler._open_regular(fifo_txt)
    finally:
        service.close()


def test_stamp_page_html_escapes_script_breakout_sequences() -> None:
    """Inline JSON globals in stamp_page_html must never emit raw </script>, <!--, or line separators."""
    from mpworkspace.site_routes import stamp_page_html

    out = stamp_page_html(
        "<html><head></head><body></body></html>",
        "</script><script>alert(1)</script><!--\u2028\u2029",
        {"a</script>.js": 1},
        capabilities={"version": "<!--</script>&"},
    )
    assert "</script><script>alert(1)" not in out
    assert "<!--" not in out
    assert "\u2028" not in out and "\u2029" not in out
    assert "\\u003c/script\\u003e" in out
