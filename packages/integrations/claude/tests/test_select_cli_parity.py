"""Behavior parity tests for the claude-select CLI and backend port.

Pure tests use temporary directories and fake tmux runners. Integration tests use a
private tmux server (`-L mp-test-<random>` under a private TMUX_TMPDIR) that is killed
in teardown; nothing touches the live `-L claude` server, a live workspace, or ~/.claude.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import importlib
import hmac
import http.server
import json
import os
import pty
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from mpcore.process import ProcessResult
from mpclaude import select_cli, select_ops, select_picker, select_watch
from mpclaude.job_names import follow_job_names, run_job_name_follower
from mpclaude.select import Backend, attach_open_windows, matches_query
from mpclaude.select_model import ProjectInfo, SelectContext, SelectTmux, WindowInfo
from mpclaude.select_ops import enter_session, plan_name_updates, popup_geometry
from mpclaude.select_picker import (
    PickResult, prompt_mkdir, prompt_remove, reload_if_changed, run_menu_entry, run_picker,
)
from mpclaude.select_rows import (
    direct_tool_entries, list_projects, list_sessions, load_last_browse_dir, read_tool_registry, render_dirs,
    render_running, render_sessions, render_static, save_last_browse_dir, scan_directories,
)
from mpclaude.select_watch import run_watch
from mpclaude.titles import (
    TitleResolver, display_width, mangle_project_path, split_halves, tail_title_pair, window_label,
)
from mpclaude.web_shell import WebClientEnv, note_web_client, sign_panel_request, web_panel

PACKAGE_SRC = Path(__file__).resolve().parents[1] / "src"
CORE_SRC = Path(__file__).resolve().parents[3] / "core" / "src"
HOST_SRC = Path(__file__).resolve().parents[3] / "host" / "src"
TMUX = shutil.which("tmux")
U = lambda n: "%08d-0000-4000-8000-%012d" % (n, n)  # noqa: E731
AI = lambda t: json.dumps({"type": "ai-title", "aiTitle": t}).encode()  # noqa: E731
CT = lambda t: json.dumps({"type": "custom-title", "customTitle": t}).encode()  # noqa: E731


def _write(path: Path, lines: Sequence[bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\n".join(lines) + b"\n")
    return path


def _result(argv: Sequence[str], rc: int = 0, out: str = "") -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=rc, stdout=out.encode(), stderr=b"", timed_out=False,
                         duration_ms=0.0)


class FakeTmux:
    """Scripted tmux runner: maps a command name to stdout (or a callable) and records argv."""

    def __init__(self, replies: dict[str, object] | None = None) -> None:
        self.replies = replies or {}
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str]) -> ProcessResult:
        argv = list(argv)
        self.calls.append(argv)
        command = next((a for a in argv[3:] if not a.startswith("-")), "")
        reply = self.replies.get(command, "")
        if callable(reply):
            reply = reply(argv)
        if isinstance(reply, tuple):
            return _result(argv, reply[0], reply[1])
        return _result(argv, 0, str(reply))

    def commands(self) -> list[list[str]]:
        return [call[3:] for call in self.calls]


def _ctx(tmp_path: Path, runner: FakeTmux | None = None, **overrides: object) -> SelectContext:
    env = {"HOME": str(tmp_path / "home"), "CLAUDE_CONFIG_DIR": str(tmp_path / "claude"),
           "CLAUDE_SELECT_TOOLS_FILE": str(tmp_path / "tools.txt"), "CLAUDE_SELECT_TMUX_BIN": "/usr/bin/false",
           "CLAUDE_SELECT_TMUX_SOCK": "mp-test-fake", "CLAUDE_SELECT_SELF": "/opt/fake/claude-select",
           "CLAUDE_SELECT_TMUX_CONF": str(tmp_path / "empty.conf"), "PATH": os.environ.get("PATH", "")}
    (tmp_path / "home").mkdir(exist_ok=True)
    ctx = SelectContext.from_env(env, runner=runner or FakeTmux())
    return replace(ctx, **overrides) if overrides else ctx


# ── Titles and tab layout ────────────────────────────────────────────────────


def test_tail_title_precedence_and_block_boundaries(tmp_path):
    cases = {
        "small": ([b'{"cwd":"/tmp"}', AI("hello"), b'{"other":1}'], "hello"),
        "newest": ([AI("old"), b'{"x":1}', AI("mid"), AI("newest")], "newest"),
        "custom-before-old-ai": ([CT("LoRA-compact-verify"), AI("older name")], "LoRA-compact-verify"),
        "custom-only": ([b'{"cwd":"/tmp"}', CT("custom only")], "custom only"),
        "custom-cleared": ([CT("compact-verify"), AI("old"), CT(""), AI("webui-fixes")], "webui-fixes"),
    }
    for name, (lines, want) in cases.items():
        assert tail_title_pair(_write(tmp_path / f"{name}.jsonl", lines))[0] == want, name
    straddle = AI("straddle")[:-1] + b',"pad":"' + b"x" * (400 * 1024) + b'"}'
    assert tail_title_pair(_write(tmp_path / "straddle.jsonl", [AI("old"), straddle, b'{"tail":1}']))[0] == "straddle"
    pad = b'{"pad":"' + b"z" * ((1 << 18) - 32) + b'"}'
    assert tail_title_pair(_write(tmp_path / "split.jsonl", [AI("split-safe"), pad]))[0] == "split-safe"
    assert tail_title_pair(tmp_path / "custom-before-old-ai.jsonl") == ("LoRA-compact-verify", True)


def test_tail_title_gives_up_quickly_on_large_untitled_transcript(tmp_path):
    path = tmp_path / "big.jsonl"
    with path.open("wb") as handle:
        row = b'{"noise":"' + b"y" * 8192 + b'"}\n'
        for _ in range(2560):
            handle.write(row)
    started = time.monotonic()
    assert tail_title_pair(path) == (None, False)
    assert time.monotonic() - started < 2.0


def test_split_halves_fits_odd_cjk_names_and_matches_ascii_rule():
    a0, a1, i0, i1, k = split_halves("编译脚本自动构建工具集")
    assert (a0, a1, i0, i1, k) == ("编译脚本自动", "构建工具集  ", "编译", "脚本", 12)
    assert split_halves("abcdefghij") == ("abcde", "fghij", "abcd", "efgh", 5)
    assert all(display_width(part) == 12 for part in (a0, a1))
    assert display_width("한글 é ＃") == 9


def test_window_label_neutralizes_tmux_formats_controls_and_caps_two_rows():
    assert window_label("a#{window_index}\tb") == "a＃{window_index} b"
    long = window_label("汉" * 20)
    assert display_width(long) == 26 and long == "汉" * 13


def test_title_resolver_precedence_custom_then_job_then_ai(tmp_path):
    claude = tmp_path / "claude"
    sid = str(uuid.uuid4())
    transcript = _write(claude / "projects" / "-w" / f"{sid}.jsonl", [AI("ai name")])
    resolver = TitleResolver(claude)
    assert resolver.resolve(sid, "fallback") == "ai name"
    job = claude / "jobs" / sid[:8] / "state.json"
    job.parent.mkdir(parents=True)
    job.write_text(json.dumps({"sessionId": sid, "name": "Interrupted coding session"}))
    os.utime(job, (1_700_000_000, 1_700_000_000))
    assert resolver.resolve(sid, "fallback") == "ai name"
    job.write_text(json.dumps({"sessionId": sid, "name": "job name"}))
    os.utime(job, (1_700_000_100, 1_700_000_100))
    assert resolver.resolve(sid, "fallback") == "job name"
    _write(transcript, [AI("ai name"), CT("manual")])
    assert TitleResolver(claude).resolve(sid, "fallback") == "manual"
    assert resolver.resolve("", "fallback") == "fallback"
    assert resolver.find_transcript("../etc") == ""


# ── Session list, recent projects, name sync planning ───────────────────────


def _session_store(tmp_path: Path) -> tuple[Path, str, Path]:
    claude = tmp_path / "claude"
    work = "/srv/example/Draft Notes/中文 项目"
    store = claude / "projects" / mangle_project_path(work)
    _write(store / f"{U(1)}.jsonl", [json.dumps({"cwd": work}).encode(), AI("older")])
    _write(store / f"{U(2)}.jsonl", [json.dumps({"cwd": work}).encode(), AI("newer")])
    _write(store / f"{U(3)}.jsonl", [AI("no cwd yet")])
    collider = "/srv/example/Draft-Notes/日本 語文"
    _write(store / f"{U(4)}.jsonl", [json.dumps({"cwd": collider}).encode(), AI("collided")])
    _write(store / f"{U(5)}.orphaned-1.jsonl", [AI("orphan")])
    _write(store / U(6) / "subagents" / "agent-x.jsonl", [AI("subagent")])
    for i, n in enumerate((1, 3, 4, 2)):
        stamp = 1_700_000_000 + i * 100
        os.utime(store / f"{U(n)}.jsonl", (stamp, stamp))
    return claude, work, store


def test_list_sessions_filters_collisions_orders_newest_and_marks_open(tmp_path):
    claude, work, _ = _session_store(tmp_path)
    assert mangle_project_path(work) == mangle_project_path("/srv/example/Draft-Notes/日本 語文")
    resolver = TitleResolver(claude)
    items = list_sessions(resolver, work, {})
    assert [i.sid for i in items] == [U(2), U(3), U(1)]
    assert items[0].action == "RESUMEID" and items[0].title == "newer" and items[0].dir == work
    rows = render_sessions(work, items)
    assert rows[3].split("\t")[:2] == ["RESUMEID", f"{U(2)}\x1f{work}"]
    opened = list_sessions(resolver, work, {U(1): "7"})
    assert opened[-1].action == "WIN" and opened[-1].win_index == "7" and "已打开 #7" in opened[-1].meta
    assert render_sessions(work, opened)[-1].startswith("WIN\t7\t● older")
    assert list_sessions(resolver, "/nonexistent/dir", {}) == []
    assert render_sessions("/nonexistent/dir", [])[-1].startswith("HEAD\t\t")


def test_session_list_and_name_sync_follow_job_state_name_unless_custom(tmp_path):
    claude, work, store = _session_store(tmp_path)
    job = claude / "jobs" / U(2)[:8] / "state.json"
    job.parent.mkdir(parents=True)
    job.write_text(json.dumps({"sessionId": U(2), "name": "compact-table-layout", "nameSource": "auto"}))
    os.utime(job, (1_700_000_900, 1_700_000_900))
    assert list_sessions(TitleResolver(claude), work, {})[0].title == "compact-table-layout"
    old_gate = str(os.path.getmtime(store / f"{U(2)}.jsonl"))
    updates = plan_name_updates([["2", U(2), "older", work, "", "", "", "", old_gate]], TitleResolver(claude))
    assert ("rename", "2", "compact-table-layout") in updates
    assert ("setopt", "2", "@tmt", f"{old_gate}:{os.path.getmtime(job)}") in updates
    _write(store / f"{U(2)}.jsonl", [json.dumps({"cwd": work}).encode(), CT("manual name"), AI("older")])
    updates = plan_name_updates([["2", U(2), "compact-table-layout", work, "", "", "", "", "0"]],
                                TitleResolver(claude))
    assert ("rename", "2", "manual name") in updates


def test_name_sync_gate_skips_unchanged_windows_without_reading(tmp_path):
    claude, work, _ = _session_store(tmp_path)

    class NoRead(TitleResolver):
        def session_title(self, transcript, sid):
            raise AssertionError("transcript read despite unchanged gate")

    resolver = NoRead(claude)
    token = resolver.gate(U(1))[1]
    assert plan_name_updates([["1", U(1), "older", work, "", "", "", "", token]], resolver) == []
    with pytest.raises(AssertionError):
        plan_name_updates([["1", U(1), "older", work, "", "", "", "", "stale"]], resolver)


def test_name_sync_claims_newest_titled_session_for_window_without_sid(tmp_path):
    claude = tmp_path / "claude"
    proj = tmp_path / "my proj"
    proj.mkdir()
    sid = str(uuid.uuid4())
    _write(claude / "projects" / mangle_project_path(str(proj)) / f"{sid}.jsonl",
           [json.dumps({"cwd": str(proj)}).encode(), AI("Claimed title")])
    updates = plan_name_updates([["3", "", "my_proj-2", str(proj), "", "", "", "", ""]], TitleResolver(claude))
    assert ("rename", "3", "Claimed title") in updates and ("setsid", "3", sid) in updates
    halves = {u[2]: u[3] for u in updates if u[0] == "setopt"}
    assert set(halves) >= {"@a0", "@a1", "@i0", "@i1", "@tmt"}
    assert plan_name_updates([["3", "", "unrelated", str(proj), "", "", "", "", ""]], TitleResolver(claude)) == []


def test_list_projects_line_gate_fallback_exclusion_and_no_cap(tmp_path):
    claude = tmp_path / "claude"
    projects = claude / "projects"
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    snap = b'{"type":"file-history-snapshot","snapshot":{"pad":"' + b"x" * 35000 + b'"}}'
    _write(projects / "-p-A" / "fat.jsonl", [AI("t")] + [snap] * 53 + [b'{"type":"user","cwd":"%s"}' % bytes(cwd)])
    _write(projects / "-p-B" / "old.jsonl", [b'{"type":"user","cwd":"%s"}' % bytes(cwd)])
    shell = _write(projects / "-p-B" / "shell.jsonl", [AI("x"), b'{"type":"mode"}'])
    os.utime(shell, (time.time() + 5, time.time() + 5))
    _write(projects / "-p-C" / "deep.jsonl", [b'{"type":"x","pad":"' + b"y" * 60 + b'"}'] * 600
           + [b'{"type":"user","cwd":"%s"}' % bytes(cwd)])
    rows = list_projects(claude)
    assert sorted(r.newest_sid for r in rows) == ["fat", "old"] and all(r.cwd == str(cwd) for r in rows)
    assert list_projects(claude, excluded={os.path.realpath(cwd)}) == []
    for i in range(13):
        d = tmp_path / f"p{i}"
        d.mkdir()
        _write(projects / f"-many-{i}" / f"{U(i)}.jsonl", [json.dumps({"cwd": str(d)}).encode()])
    assert len(list_projects(claude)) == 15
    assert sum(r.startswith("RHERE\t") for r in render_static([], list_projects(claude), tmp_path / "t")) == 15


# ── Tool registry and menu rows ──────────────────────────────────────────────


REGISTRY = """# comment

failer   | Fails      | ~                 | "$REPO/bin/fake" fail
okay     | Exits ok   |                   | "$REPO/bin/fake" ok
piped    | Pipes      | {space}           | printf 'a|b\\n' | tr '|' '+' > out.txt; "$REPO/bin/fake" ok
envtool  |            | ~                 | env > "{root}/env.out"
nodir    | No dir     | {root}/missing    | true
sleeper  | Sleeps     | ~                 | sleep 60
legacy   | Old window | ~                 | sleep 60
bad name | Spaces     | ~                 | true
menu     | Reserved   | ~                 | true
nocmd    | No command | ~                 |
sleeper  | Duplicate  | ~                 | true
"""


def _registry(root: Path, home: Path) -> Path:
    (root / "dir with space").mkdir(exist_ok=True)
    path = root / "tools.txt"
    path.write_text(REGISTRY.format(root=root, space=root / "dir with space"), encoding="utf-8")
    return path


def test_tool_registry_parses_rows_and_reports_bad_lines_with_line_numbers(tmp_path):
    home = tmp_path / "home"
    tools = read_tool_registry(_registry(tmp_path, home), home=home)
    good = [t for t in tools if not t.is_warning]
    bad = [t.label for t in tools if t.is_warning]
    assert [t.name for t in good] == ["failer", "okay", "piped", "envtool", "nodir", "sleeper", "legacy"]
    assert [b.split(":")[0] for b in bad] == ["第 10 行", "第 11 行", "第 12 行", "第 13 行"]
    assert "和第 8 行重复" in bad[3]
    piped = next(t for t in good if t.name == "piped")
    assert piped.cmd == "printf 'a|b\\n' | tr '|' '+' > out.txt; \"$REPO/bin/fake\" ok"
    envtool = next(t for t in good if t.name == "envtool")
    assert (envtool.label, envtool.dir) == ("envtool", str(home))
    assert next(t for t in good if t.name == "okay").dir == str(home)
    rows = render_static(tools, [], tmp_path / "tools.txt")
    assert "TOOL\tfailer\t◇ Fails" in rows
    assert any(r.startswith("HEAD\t\t") and "⚠ 工具登记表 第 10 行" in r for r in rows)
    missing = read_tool_registry(tmp_path / "no-such-file.txt", home=home)
    assert len(missing) == 1 and missing[0].is_warning and "无法读取" in missing[0].label


def test_menu_row_renderers_keep_action_key_display_contract(tmp_path):
    running = render_running([["1", "proj", "/w/proj", "1", ""], ["2", "menu", "", "", ""],
                              ["3", "menu", "", "", "1"], ["4", "tool", "", "0", ""]])
    assert running[1].startswith("WIN\t1\t\x1b[1;91m🔔\x1b[0m 1  proj  \x1b[2mproj")
    assert running[2].startswith("WIN\t4\t● 4  tool")
    assert len(running) == 3
    assert render_running([])[-1].startswith("HEAD\t\t")
    (tmp_path / "b").mkdir()
    (tmp_path / "a").mkdir()
    (tmp_path / ".hidden").mkdir()
    dirs = render_dirs(str(tmp_path), home=str(tmp_path))
    assert [r.split("\t")[0] for r in dirs] == ["HEAD", "HEAD", "MKDIR", "NEW", "RHERE", "DIR", "DIR", "DIR"]
    assert dirs[5] == f"DIR\t{tmp_path.parent}\t.. (上级)" and dirs[6].endswith("📁 a/")
    assert not any(row.endswith(".. (上级)") for row in render_dirs("/", home="/"))


def test_pure_helpers_for_tui(tmp_path):
    windows = [WindowInfo("3", "n", str(tmp_path), "", False, False, "n"),
               WindowInfo("4", "m", "", "sid-x", False, False, "m")]
    projects = [ProjectInfo(str(tmp_path), "meta", "nope"), ProjectInfo("/x", "meta", "sid-x")]
    assert [p.open_win for p in attach_open_windows(projects, windows)] == ["3", "4"]
    assert matches_query("Foo bar", "the FOO", "barn") and not matches_query("zzz", "foo")


# ── Job-name follower ────────────────────────────────────────────────────────


def _job_fixture(tmp_path: Path, *, source: str = "auto", names: Sequence[str] = ("first", "renamed")) -> tuple[Path, Path, str]:
    config = tmp_path / "claude"
    sid = str(uuid.uuid4())
    records = [json.dumps({"type": "agent-name", "sessionId": sid, "agentName": n}, separators=(",", ":")).encode()
               for n in names]
    _write(config / "projects" / "-w" / f"{sid}.jsonl", [b'{"type":"user"}', *records])
    state = config / "jobs" / sid[:8] / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"sessionId": sid, "name": names[0], "nameSource": source, "updatedAt": 5},
                                indent=2, ensure_ascii=False))
    state.chmod(0o640)
    return config, state, sid


def test_job_name_follower_writes_newest_agent_name_atomically(tmp_path):
    config, state, _ = _job_fixture(tmp_path)
    memory_path = tmp_path / "state" / "job-names.json"
    assert run_job_name_follower(config, memory_path) == 0
    data = json.loads(state.read_text())
    assert data["name"] == "renamed" and data["updatedAt"] == 5
    assert stat.S_IMODE(state.stat().st_mode) == 0o640
    assert [p.name for p in state.parent.iterdir() if p.name.startswith("state.json")] == ["state.json"]
    assert stat.S_IMODE(memory_path.stat().st_mode) == 0o600
    log = (tmp_path / "state" / "job-names.log").read_text().splitlines()
    assert json.loads(log[-1])["event"] == "renamed"


def test_job_name_follower_respects_user_names_format_and_write_budget(tmp_path):
    config, state, _ = _job_fixture(tmp_path, source="user")
    before = state.read_bytes()
    follow_job_names(config, {})
    assert state.read_bytes() == before
    config2, state2, _ = _job_fixture(tmp_path / "two")
    state2.write_text(json.dumps(json.loads(state2.read_text())))
    events: list[dict] = []
    follow_job_names(config2, {}, log=lambda **e: events.append(e))
    assert events[-1]["event"] == "rename_failed" and "renamed" not in state2.read_text()
    config3, state3, _ = _job_fixture(tmp_path / "three")
    memory: dict = {}
    events.clear()
    original = state3.read_text()
    for _ in range(5):
        follow_job_names(config3, memory, log=lambda **e: events.append(e))
        state3.write_text(original)
    assert [e["event"] for e in events] == ["renamed", "renamed", "renamed", "gave_up"]
    dry_config, dry_state, _ = _job_fixture(tmp_path / "dry")
    before = dry_state.read_bytes()
    follow_job_names(dry_config, {}, dry_run=True)
    assert dry_state.read_bytes() == before


# ── WebUI split panel protocol ───────────────────────────────────────────────


KEY = "cd" * 32


class PanelMock:
    """Loopback stand-in for the workspace panel endpoint verifying the signed envelope."""

    def __init__(self, key: bytes) -> None:
        self.calls: list[tuple[str, dict, bool, dict]] = []
        self.status, self.body = 200, {"ok": True, "delivered": 1}
        mock = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server API
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                ts = self.headers.get("X-Systerm-Panel-Ts", "")
                want = hmac.new(key, ts.encode() + b"\n" + raw, hashlib.sha256).hexdigest()
                ok = hmac.compare_digest(want, self.headers.get("X-Systerm-Panel-Sig", "")) and abs(time.time() - int(ts)) < 60
                mock.calls.append((self.path, json.loads(raw or b"{}"), ok, dict(self.headers)))
                code, body = (mock.status, mock.body) if ok else (403, {"ok": False})
                payload = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def panel_key(tmp_path):
    path = tmp_path / "web-key"
    path.write_text(KEY + "\n", encoding="ascii")
    path.chmod(0o600)
    return path


def _client_listing(url: str, key: Path, *, role: str = "web-main", pid: str = "4242") -> FakeTmux:
    identity = f"/dev/ttys009 {pid}"
    main = identity if role == "web-main" else ""
    split = identity if role == "web-split" else ""
    row = "\x1f".join(("/dev/ttys009", identity, main, split, url, str(key)))
    return FakeTmux({"list-clients": row + "\n"})


def test_web_panel_signs_for_workspace_and_requires_delivery(tmp_path, panel_key):
    mock = PanelMock(KEY.encode())
    try:
        ctx = _ctx(tmp_path, _client_listing(mock.url, panel_key))
        assert web_panel(ctx, "toggle", "/dev/ttys009") is True
        path, body, ok, headers = mock.calls[-1]
        assert (path, body, ok) == ("/api/systerm/panel", {"action": "toggle", "client_pid": 4242}, True)
        assert not {"Origin", "Referer", "X-Forwarded-For"} & set(headers)
        mock.body = {"ok": True, "delivered": 0}
        assert web_panel(ctx, "open", "/dev/ttys009") is False
        mock.body = {"ok": True, "action": "open", "client_pid": 4242}
        assert web_panel(ctx, "open", "/dev/ttys009") is False
        mock.status, mock.body = 404, {"ok": True, "delivered": 1}
        assert web_panel(ctx, "close", "/dev/ttys009") is False
    finally:
        mock.close()
    assert sign_panel_request(b"k" * 32, "100", b"{}") == hmac.new(b"k" * 32, b"100\n{}", hashlib.sha256).hexdigest()


def test_web_panel_fails_closed_before_any_request(tmp_path, panel_key):
    sent: list[object] = []

    def opener(request, timeout):
        sent.append(request)
        return b'{"ok":true,"delivered":1}'

    for url in ("http://10.0.0.5:8850", "https://127.0.0.1:8850", "http://localhost:8850"):
        assert not web_panel(_ctx(tmp_path, _client_listing(url, panel_key)), "open", "/dev/ttys009", opener=opener)
    short = tmp_path / "short-key"
    short.write_text("abc")
    assert not web_panel(_ctx(tmp_path, _client_listing("http://127.0.0.1:1", short)), "open", "/dev/ttys009",
                         opener=opener)
    ctx = _ctx(tmp_path, _client_listing("http://127.0.0.1:1", panel_key))
    assert not web_panel(ctx, "explode", "/dev/ttys009", opener=opener)
    assert not web_panel(ctx, "open", "/dev/other", opener=opener)
    assert not web_panel(ctx, "open", "-c;kill", opener=opener)
    assert sent == []
    assert web_panel(ctx, "open", "/dev/ttys009", opener=opener) and len(sent) == 1


def test_compact_cli_and_action_call_tmux_move_window_r(tmp_path):
    from mpclaude.select_cli import main as cli_main
    from mpclaude.select_ops import run_action

    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        return ProcessResult(argv=list(argv), returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=1.0)

    ctx = SelectContext.from_env({"HOME": str(tmp_path)}, runner=fake_run)
    assert run_action(ctx, ["compact"]) == 0
    assert Path(calls[-1][0]).name == "tmux"
    assert calls[-1][1:] == ["-L", "claude", "move-window", "-r", "-t", "=code"]

    calls.clear()
    rc = cli_main(["--compact"], env={"HOME": str(tmp_path)}, runner=fake_run)
    assert rc == 0
    assert Path(calls[-1][0]).name == "tmux"
    assert calls[-1][1:] == ["-L", "claude", "move-window", "-r", "-t", "=code"]


def test_web_panel_client_drives_real_workspace_panel_endpoint(tmp_path, panel_key):
    """The real claude-select client signs; the real workspace handler verifies and pushes to the page."""
    import asyncio

    from tornado.httpclient import HTTPRequest
    from tornado.httpserver import HTTPServer
    from tornado.netutil import bind_sockets
    from tornado.websocket import websocket_connect

    from mpworkspace.app import close_workspace_app, create_workspace_app
    from mpworkspace.config import WorkspaceConfig
    from mpworkspace.pty_bridge import PtyTerminalService
    from mpworkspace.tmux_ops import ensure_systerm_key

    async def run() -> None:
        sockets = bind_sockets(0, address="127.0.0.1")
        url = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
        (tmp_path / "docs").mkdir()
        config = WorkspaceConfig(docs_root=tmp_path / "docs", state_dir=tmp_path / "state",
                                 cache_dir=tmp_path / "cache", allowed_origins={url})
        key_path = ensure_systerm_key(config.resolved_systerm_key_path())
        sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]
        terminal = PtyTerminalService(config, main_argv=sleeper, sys_argv=sleeper)
        app = create_workspace_app(config, terminal_service=terminal)
        server = HTTPServer(app)
        server.add_sockets(sockets)
        page = None
        try:
            page = await websocket_connect(HTTPRequest(url.replace("http", "ws") + "/ws", headers={"Origin": url}))
            assert json.loads(await page.read_message()) == ["setup", {}]
            pid = terminal.session_for("main").pid
            loop = asyncio.get_running_loop()
            ctx = _ctx(tmp_path, _client_listing(url, key_path, pid=str(pid)))
            assert await loop.run_in_executor(None, web_panel, ctx, "toggle", "/dev/ttys009") is True
            frame = json.loads(await asyncio.wait_for(page.read_message(), 5))
            while frame[0] != "panel":
                frame = json.loads(await asyncio.wait_for(page.read_message(), 5))
            assert frame[:2] == ["panel", "toggle"]
            stranger = _ctx(tmp_path, _client_listing(url, key_path, pid=str(os.getpid())))
            assert await loop.run_in_executor(None, web_panel, stranger, "open", "/dev/ttys009") is False
            forged = _ctx(tmp_path, _client_listing(url, panel_key, pid=str(pid)))
            assert await loop.run_in_executor(None, web_panel, forged, "open", "/dev/ttys009") is False
        finally:
            if page is not None:
                page.close()
                while await asyncio.wait_for(page.read_message(), 5) is not None:
                    continue
            server.stop()
            await asyncio.wait_for(server.close_all_connections(), 5)
            close_workspace_app(app)

    asyncio.run(run())


def test_note_web_client_registers_role_identity_and_workspace_location(tmp_path):
    runner = FakeTmux()
    web = WebClientEnv(role="web-split", url="http://127.0.0.1:9", key_path="/k")
    assert note_web_client(_ctx(tmp_path, runner), web, tty="/dev/ttys004", pid=77)
    assert runner.commands() == [["set-option", "-s", "--", "@cs_web_split", "/dev/ttys004 77"],
                                 ["set-option", "-s", "--", "@cs_web_url", "http://127.0.0.1:9"],
                                 ["set-option", "-s", "--", "@cs_web_key", "/k"]]
    assert not note_web_client(_ctx(tmp_path, FakeTmux()), WebClientEnv(role="other"), tty="/dev/ttys004", pid=1)
    env = {"CLAUDE_SELECT_CLIENT_ROLE": "web-main", "CLAUDE_SELECT_WEB_URL": "u", "CLAUDE_SELECT_WEB_KEY": "k",
           "CLAUDE_SELECT_NATIVE_SELECTION": "1", "KEEP": "1"}
    assert WebClientEnv.take_from(env) == WebClientEnv("web-main", "u", "k", "1") and env == {"KEEP": "1"}


# ── Popup geometry, watcher lock, picker loop, menu entry ────────────────────


def test_popup_geometry_matches_desktop_and_phone_rules():
    assert popup_geometry(63, 30) == ("100%", "100%", "0", "0")
    assert popup_geometry(140, 38) == ("136", "34", "2", "2")
    assert popup_geometry(300, 90) == ("200", "86", "50", "2")
    assert popup_geometry(98, 18) == ("98", "18", "0", "0")


def test_last_browse_dir_persists_and_falls_back_to_existing_ancestor(tmp_path):
    home = tmp_path / "home"
    deep = home / "work" / "proj" / "sub"
    deep.mkdir(parents=True)
    env = {"MPCLAUDE_STATE_DIR": str(tmp_path / "state")}
    assert load_last_browse_dir(str(home), env=env) == str(home)
    save_last_browse_dir(str(deep), env=env)
    assert load_last_browse_dir(str(home), env=env) == str(deep)
    # Deleting the saved leaf falls back to its nearest surviving ancestor.
    deep.rmdir()
    assert load_last_browse_dir(str(home), env=env) == str(deep.parent)
    # Deleting the whole subtree falls back to home.
    shutil.rmtree(home / "work")
    assert load_last_browse_dir(str(home), env=env) == str(home)


def test_scan_directories_expands_nested_tree_and_guards_symlink_cycles(tmp_path):
    a = tmp_path / "alpha"
    nested = a / "nested"
    leaf = nested / "leaf"
    leaf.mkdir(parents=True)
    b = tmp_path / "beta"
    b.mkdir()
    os.symlink(str(a), str(nested / "loop"))

    resolved, collapsed, err = scan_directories(str(tmp_path), home=str(tmp_path))
    assert err == "" and resolved == str(tmp_path)
    by_name = {e.name: e for e in collapsed}
    assert by_name["alpha"].has_children is True and by_name["alpha"].expanded is False
    assert by_name["beta"].has_children is False and by_name["beta"].depth == 0
    assert "nested" not in by_name

    _, expanded_once, _ = scan_directories(str(tmp_path), home=str(tmp_path), expanded={str(a)})
    names = [(e.name, e.depth, e.expanded, e.has_children) for e in expanded_once if not e.is_parent]
    assert names == [
        ("alpha", 0, True, True),
        ("nested", 1, False, True),
        ("beta", 0, False, False),
    ]

    _, expanded_twice, _ = scan_directories(str(tmp_path), home=str(tmp_path), expanded={str(a), str(nested)})
    names2 = [(e.name, e.depth) for e in expanded_twice if not e.is_parent]
    assert ("leaf", 2) in names2 and ("loop", 2) in names2
    # Expanding the symlink cycle back to alpha must not recurse infinitely.
    _, cyclic, _ = scan_directories(
        str(tmp_path), home=str(tmp_path), expanded={str(a), str(nested), str(nested / "loop")},
    )
    assert len(cyclic) < 20


def test_direct_action_and_static_rows_expose_bypass_launchers(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    runner = FakeTmux({"list-windows": "", "new-window": "7\n"})
    ctx = _ctx(tmp_path, runner)
    assert select_ops.run_action(ctx, ["direct", "claude", str(work), "sid-123"]) == 0
    cmds = runner.commands()
    new_win = next(c for c in cmds if c and c[0] == "new-window")
    assert "--enter-direct" in new_win and "claude" in new_win and str(work) in new_win and "sid-123" in new_win
    assert ["set-option", "-w", "-t", "=code:7", "--", "@tool", "direct-claude"] in cmds
    assert ["set-option", "-w", "-t", "=code:7", "--", "@sid", "sid-123"] in cmds
    # Codex and AGY now support direct resume (explicit id, @last, @pick); unsafe ids are still rejected.
    assert select_ops.run_action(ctx, ["direct", "codex", str(work), "sid-123"]) == 0
    assert select_ops.run_action(ctx, ["direct", "codex", str(work), "@pick"]) == 0
    assert select_ops.run_action(ctx, ["direct", "codex", str(work), "../bad"]) == 1
    assert select_ops.run_action(ctx, ["direct", "agy", str(work)]) == 0
    assert select_ops.run_action(ctx, ["direct", "agy", str(work), "@last"]) == 0
    assert select_ops.run_action(ctx, ["direct", "agy", str(work), "agy-sid-1"]) == 0
    # Built-in direct entries appear in render_static and direct_tool_entries.
    assert [(t.direct_agent, t.direct_sid) for t in direct_tool_entries()] == [
        ("claude", ""), ("codex", ""), ("codex", "@pick"), ("agy", ""), ("agy", "@last"),
    ]
    static = render_static([], [], tmp_path / "tools.txt")
    assert [r.split("\t")[:2] for r in static if r.startswith("DIRECT\t")] == [
        ["DIRECT", "claude"],
        ["DIRECT", "codex"],
        ["DIRECT", "codex\x1f@pick"],
        ["DIRECT", "agy"],
        ["DIRECT", "agy\x1f@last"],
    ]


def test_watch_is_single_instance_reclaims_stale_locks_and_exits_with_server(tmp_path):
    ctx = _ctx(tmp_path)
    sleeper = subprocess.Popen(["/bin/sleep", "30"])
    ticks: list[int] = []
    results: list[int] = []
    try:
        lockdir = select_watch.watch_lockdir(tmp_path, str(sleeper.pid), ctx.tmux.socket_name, None)
        lockdir.mkdir()
        (lockdir / "pid").write_text("999999\n")
        first = threading.Thread(target=lambda: results.append(run_watch(
            ctx, str(sleeper.pid), root=tmp_path, tick=lambda: ticks.append(1), interval=0.05)), daemon=True)
        first.start()
        deadline = time.monotonic() + 5
        while not ticks and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ticks and (lockdir / "pid").read_text().strip() == str(os.getpid())

        def second_tick() -> None:
            raise AssertionError("a second watcher ran while the first held the lock")

        assert run_watch(ctx, str(sleeper.pid), root=tmp_path, tick=second_tick, interval=0.05) == 0
        assert first.is_alive()
        sleeper.terminate()
        sleeper.wait(timeout=5)
        first.join(timeout=5)
        assert results == [0] and not lockdir.exists()
    finally:
        if sleeper.poll() is None:
            sleeper.kill()
            sleeper.wait(timeout=5)
    assert run_watch(ctx, "not-a-pid", root=tmp_path, tick=lambda: None) == 1
    assert run_watch(ctx, "0", root=tmp_path, tick=lambda: None) == 1


def _picker_recorder(ctx_calls: list[str], steps: list[PickResult]) -> Callable[..., PickResult]:
    def pick(ctx, bdir, sdir, mode):
        ctx_calls.append(f"pick {bdir} {sdir}")
        return steps.pop(0) if steps else PickResult("", "", bdir)
    return pick


def test_run_picker_pending_selection_runs_without_reopening_picker(tmp_path, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(select_ops, "open_tool", lambda ctx, name: calls.append(f"open_tool {name}") or True)
    rc = run_picker(_ctx(tmp_path), "once", ["--pending", "TOOL", "ledger", "/tmp"],
                    pick=_picker_recorder(calls, []), sync=lambda ctx: calls.append("sync"), fingerprint=lambda: "1")
    assert rc == 0 and calls == ["open_tool ledger"]


def test_run_picker_keeps_browse_dir_through_history_and_pending_dir(tmp_path):
    home = tmp_path / "home"
    child = home / "child space"
    child.mkdir(parents=True)
    ctx = _ctx(tmp_path)
    calls: list[str] = []
    steps = [PickResult("RHERE", str(child), str(child)), PickResult("BACK", "", str(child))]
    run_picker(ctx, "once", (), pick=_picker_recorder(calls, steps), sync=lambda c: calls.append("sync"),
               fingerprint=lambda: "1")
    assert calls == ["sync", f"pick {home} ", "sync", f"pick {child} {child}", "sync", f"pick {child} "]
    calls.clear()
    run_picker(ctx, "once", ["--pending", "DIR", str(child), str(home)], pick=_picker_recorder(calls, []),
               sync=lambda c: calls.append("sync"), fingerprint=lambda: "1")
    assert calls[:2] == ["sync", f"pick {child} "]


@pytest.mark.parametrize("action", ["", "__QUIT__"])
def test_run_picker_loop_exits_when_detach_fails(tmp_path, action):
    runner = FakeTmux({"detach-client": (1, "")})
    selections = iter([PickResult(action, "", str(tmp_path))])

    assert run_picker(_ctx(tmp_path, runner), "loop", pick=lambda *_: next(selections),
                      sync=lambda _: None, fingerprint=lambda: "1") == 0
    assert runner.commands() == [["detach-client"]]


def test_reload_if_changed_execs_new_code_with_the_pending_choice(tmp_path):
    ctx = _ctx(tmp_path)
    execs: list[list[str]] = []
    pick = PickResult("TOOL", "ledger", "/tmp")
    reload_if_changed(ctx, "loop", "1", pick, exec_fn=lambda p, a: execs.append(list(a)), fingerprint=lambda: "2",
                      syntax_ok=lambda: True)
    assert execs == [["/opt/fake/claude-select", "--menu", "--pending", "TOOL", "ledger", "/tmp"]]
    reload_if_changed(ctx, "loop", "1", pick, exec_fn=lambda p, a: execs.append(list(a)), fingerprint=lambda: "1",
                      syntax_ok=lambda: True)
    reload_if_changed(ctx, "once", "1", pick, exec_fn=lambda p, a: execs.append(list(a)), fingerprint=lambda: "2",
                      syntax_ok=lambda: False)
    assert len(execs) == 1


def test_run_menu_entry_hot_reload_and_fzf_fallback(tmp_path):
    ctx = _ctx(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    picked: list[tuple] = []
    execs: list[list[str]] = []

    def picker(c, mode, args, env=None):
        picked.append((mode, list(args)))
        return 0

    def tui_sequence(rcs):
        seq = list(rcs)
        return lambda c, m, d: (seq.pop(0), str(work))

    env = {"CLAUDE_SELECT_UI": "tui"}
    assert run_menu_entry(ctx, "once", (), env=env, tui=tui_sequence([0]), picker=picker) == 0 and picked == []
    run_menu_entry(ctx, "once", (), env=env, tui=tui_sequence([75, 3]), picker=picker,
                   exec_fn=lambda p, a: execs.append(list(a)), syntax_ok=lambda: True)
    assert execs == [["/opt/fake/claude-select", "--switch", "--dir", str(work)]]
    assert picked == [("once", ["--pending", "DIR", str(work), str(work)])]
    picked.clear()
    run_menu_entry(ctx, "loop", (), env={"CLAUDE_SELECT_UI": "fzf"}, tui=tui_sequence([]), picker=picker)
    run_menu_entry(ctx, "loop", ["--pending", "WIN", "3", "/"], env=env, tui=tui_sequence([]), picker=picker)
    assert picked == [("loop", []), ("loop", ["--pending", "WIN", "3", "/"])]


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
def test_run_menu_entry_loop_propagates_signal_exit(tmp_path, sig):
    runner = FakeTmux()
    rc = 128 + int(sig)
    exits = iter([(rc, "")])

    assert run_menu_entry(_ctx(tmp_path, runner), "loop", env={}, tui=lambda *_: next(exits),
                          picker=lambda *a, **kw: pytest.fail("signal exit must not fall back to fzf")) == rc
    assert runner.commands() == []


def test_run_menu_entry_loop_exits_when_tmux_session_is_gone(tmp_path):
    runner = FakeTmux({"has-session": (1, "")})
    ctx = _ctx(tmp_path, runner)
    exits = iter([(0, "")])

    assert run_menu_entry(ctx, "loop", env={}, tui=lambda *_: next(exits)) == 0
    assert runner.commands() == [["has-session", "-t", f"={ctx.session}"]]


@pytest.mark.parametrize("rc", [0, 1, select_picker.HOT_RELOAD_EXIT_CODE])
def test_run_menu_entry_loop_exits_when_real_terminal_is_lost(tmp_path, monkeypatch, rc):
    terminal_checks = iter([True, False])
    exits = iter([(rc, "")])
    monkeypatch.setattr(select_picker, "_stdin_is_live_tty", lambda: next(terminal_checks))
    monkeypatch.setattr(select_picker, "try_run_tui", lambda *a, **kw: next(exits))
    monkeypatch.setattr(select_picker, "fzf_pick", lambda *a, **kw: pytest.fail("must not open fzf without a tty"))

    assert run_menu_entry(_ctx(tmp_path), "loop", env={}, syntax_ok=lambda: True,
                          exec_fn=lambda *_: pytest.fail("must not reload without a tty")) == rc


def test_try_run_tui_passes_legacy_argv_and_falls_back_on_failure(tmp_path, monkeypatch, capsys):
    ctx = _ctx(tmp_path, FakeTmux(), self_argv=(sys.executable, "-m", "mpclaude"))
    env = {"CLAUDE_SELECT_UI": "tui", "CLAUDE_SELECT_RUNTIME_DIR": str(tmp_path)}
    seen: dict = {}

    def fake_run_tui(argv, *, socket_path=None):
        seen["argv"], seen["socket"] = list(argv), socket_path
        Path(argv[argv.index("--dir-file") + 1]).write_text(str(tmp_path) + "\n")
        return 75

    assert select_picker.try_run_tui(ctx, "loop", "/start", env=env, load=lambda: fake_run_tui) == (75, str(tmp_path))
    argv = seen["argv"]
    assert argv[:4] == ["--mode", "loop", "--self", f"{sys.executable} -m mpclaude"]
    assert argv[argv.index("--tmux-sock") + 1] == "mp-test-fake" and "--script-mtime" not in argv
    assert not list(tmp_path.glob("cs-dir.*"))

    def broken(argv, *, socket_path=None):
        raise RuntimeError("boom")

    assert select_picker.try_run_tui(ctx, "once", "/start", env=env, load=lambda: broken) == (1, "")
    assert "boom" in capsys.readouterr().err
    assert select_picker.try_run_tui(ctx, "once", "/", env={"CLAUDE_SELECT_UI": "fzf"}, load=lambda: broken) == (1, "")

    def missing():
        raise ImportError("no run_tui")

    assert select_picker.try_run_tui(ctx, "once", "/", env=env, load=missing) == (1, "")
    monkeypatch.setattr(select_picker.importlib.util, "find_spec", lambda name: None)
    assert select_picker.try_run_tui(ctx, "once", "/", env=env, load=lambda: fake_run_tui) == (1, "")



def test_prompt_mkdir_creates_one_level_and_rejects_unsafe_names(tmp_path, capsys):
    for reply in ("  ../escape/new  ", "", "..", "a\x01b"):
        assert prompt_mkdir(str(tmp_path), read_line=lambda r=reply: r, sleep=lambda s: None) == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == ["new"]
    out = capsys.readouterr().out
    assert out.count("已取消。") == 3 and "✓ 已建" in out
    assert prompt_mkdir(str(tmp_path / "missing"), read_line=lambda: "x", sleep=lambda s: None) == 0
    assert "目录不存在" in capsys.readouterr().out


def test_prompt_remove_confirms_before_closing_windows_or_removing_empty_folders(tmp_path, capsys):
    empty, full = tmp_path / "empty", tmp_path / "full"
    empty.mkdir()
    (full / "x").mkdir(parents=True)
    ctx = _ctx(tmp_path)
    prompt_remove(ctx, "DIR", str(empty), read_line=lambda: "n", sleep=lambda s: None)
    assert empty.is_dir() and "已取消。" in capsys.readouterr().out
    prompt_remove(ctx, "DIR", str(full), read_line=lambda: "y", sleep=lambda s: None)
    assert full.is_dir() and "删不了" in capsys.readouterr().out
    prompt_remove(ctx, "DIR", str(empty), read_line=lambda: "yes", sleep=lambda s: None)
    assert not empty.exists()
    runner = FakeTmux({"display-message": lambda argv: "@3\tproj\t/w\t\n" if "#{window_id}" in argv[-1] else "proj\n",
                       "list-windows": "0\t@1\n1\t@3\n"})
    prompt_remove(_ctx(tmp_path, runner), "WIN", "1", read_line=lambda: "Y", sleep=lambda s: None)
    assert "✓ 已关:proj" in capsys.readouterr().out and ["kill-window", "-t", "@3"] in runner.commands()
    prompt_remove(_ctx(tmp_path, FakeTmux()), "HEAD", "", read_line=lambda: "y", sleep=lambda s: None)

# ── CLI dispatch, enter, backend ─────────────────────────────────────────────


def _cli_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {"HOME": str(tmp_path / "home"), "CLAUDE_CONFIG_DIR": str(tmp_path / "claude"),
           "CLAUDE_SELECT_TOOLS_FILE": str(tmp_path / "tools.txt"), "CLAUDE_SELECT_TMUX_BIN": "/usr/bin/false",
           "CLAUDE_SELECT_TMUX_SOCK": "mp-test-fake", "CLAUDE_SELECT_SELF": "/opt/fake/claude-select",
           "CLAUDE_SELECT_TMUX_CONF": str(tmp_path / "empty.conf"), "PATH": os.environ.get("PATH", "")}
    (tmp_path / "home").mkdir(exist_ok=True)
    env.update(extra)
    return env


def test_cli_exit_codes_and_environment_scrubbing(tmp_path, capsysbinary):
    runner = FakeTmux({"display-message": (1, "")})
    env = _cli_env(tmp_path, CLAUDE_SELECT_CLIENT_ROLE="web-main", CLAUDE_SELECT_WEB_KEY="/k")
    assert select_cli.main(["--data", "bogus"], env=env, runner=runner) == 2
    assert "CLAUDE_SELECT_CLIENT_ROLE" not in env and "CLAUDE_SELECT_WEB_KEY" not in env
    assert select_cli.main(["--action", "bogus"], env=env, runner=runner) == 2
    for bad in ("abc", "", "01", "-1"):
        assert select_cli.main(["--action", "killwin", bad], env=env, runner=runner) == 1
    assert select_cli.main(["--action", "win", "x;y"], env=env, runner=runner) == 1
    assert select_cli.main(["--help"], env=env, runner=runner) == 0
    assert select_cli.main(["--list"], env=dict(env, CLAUDE_SELECT_TMUX_SOCK="bad/name"), runner=runner) == 2
    assert select_cli.main(["--close-popup"], env=env, runner=runner) == 0
    assert select_cli.main(["--toggle-shell", "-bad"], env=env, runner=runner) == 1
    capsysbinary.readouterr()
    (tmp_path / "tools.txt").write_text("demo | Demo | ~ | echo hi\nbad name | x | ~ | y\n")
    assert select_cli.main(["--data", "tools"], env=env, runner=runner) == 0
    out = capsysbinary.readouterr().out.decode()
    assert out.splitlines() == [f"demo\tDemo\t{tmp_path / 'home'}\techo hi", out.splitlines()[1]]
    assert out.splitlines()[1].startswith("!\t第 2 行:")
    assert select_cli.main(["--data", "running"], env=env, runner=FakeTmux({"list-windows": (1, "")})) == 1
    assert select_cli.main(["--data", "recent"], env=env, runner=runner) == 0


def test_tools_registry_defaults_to_user_file_then_bundled_template(tmp_path):
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg"), "CLAUDE_SELECT_TMUX_BIN": "/usr/bin/false"}
    bundled = SelectContext.from_env(env, runner=FakeTmux()).tools_file
    assert bundled.name == "claude-select-tools.txt" and bundled.parent.name == "assets" and bundled.is_file()
    assert [t for t in read_tool_registry(bundled) if not t.is_warning] == []
    user = tmp_path / "cfg" / "mpclaude" / "claude-select-tools.txt"
    user.parent.mkdir(parents=True)
    user.write_text("demo | Demo | ~ | true\n")
    assert SelectContext.from_env(env, runner=FakeTmux()).tools_file == user
    explicit = SelectContext.from_env(dict(env, CLAUDE_SELECT_TOOLS_FILE=str(tmp_path / "x.txt")), runner=FakeTmux())
    assert explicit.tools_file == tmp_path / "x.txt" and explicit.tools_repo == tmp_path


def test_cli_without_tmux_execs_dedicated_server_session(tmp_path, monkeypatch):
    fake_tmux = tmp_path / "tmux"
    fake_tmux.write_text("#!/bin/sh\nexit 0\n")
    fake_tmux.chmod(0o700)
    execs: list[list[str]] = []
    env = _cli_env(tmp_path, CLAUDE_SELECT_TMUX_BIN=str(fake_tmux), TMUX_CLIENT_FEATURES="RGB")
    assert select_cli.main([], env=env, runner=FakeTmux(), exec_fn=lambda p, a: execs.append(list(a))) == 1
    assert execs == [[str(fake_tmux), "-L", "mp-test-fake", "-T", "RGB", "new-session", "-A", "-D", "-s", "code",
                      "-n", "menu", "--", "/opt/fake/claude-select", "--launcher"]]


def test_anchor_check_uses_supervisor_host_tree_owner_and_manages_only_the_default_socket(tmp_path, monkeypatch):
    host = importlib.import_module("mpclaude.session_supervisor_host")
    launched: list[list[str]] = []
    monkeypatch.setattr(select_cli, "run_argv", lambda argv, timeout=0: launched.append(list(argv)) or _result(argv))
    monkeypatch.setattr(select_cli, "_launchd_pid", lambda probe, label: {"job.tmux": 500}.get(label))
    monkeypatch.setattr(select_cli, "ANCHOR_WAIT_TICKS", 2)
    monkeypatch.setattr(select_cli, "ANCHOR_WAIT_S", 0)
    monkeypatch.setattr(host, "process_table", lambda runner=None: {77: (1, "/usr/sbin/sshd"), 500: (1, "anchor")})
    env = {"MPCLAUDE_ANCHOR_LABELS": "job.tmux,job.web", "PATH": os.environ.get("PATH", "")}
    private = _ctx(tmp_path, FakeTmux({"display-message": (1, "")}))
    assert select_cli._ensure_anchor(private, {"PATH": ""}) == "" and launched == []
    up = _ctx(tmp_path, FakeTmux({"display-message": "4242\n"}))
    monkeypatch.setattr(host, "responsible_pid", lambda pid: 500 if pid == 4242 else None)
    assert select_cli._ensure_anchor(up, env) == ""
    monkeypatch.setattr(host, "responsible_pid", lambda pid: 77)
    warning = select_cli._ensure_anchor(up, env)
    assert "sshd" in warning and "pid 77" in warning and "job.tmux" in warning
    down = _ctx(tmp_path, FakeTmux({"display-message": (1, "")}))
    assert "job.tmux" in select_cli._ensure_anchor(down, env)
    assert launched[-1] == ["launchctl", "kill", "SIGHUP", f"gui/{os.getuid()}/job.tmux"]
    select_cli._ensure_anchor(down, dict(env, MPCLAUDE_ANCHOR_LABELS="job.off"))
    assert launched[-1] == ["launchctl", "kickstart", f"gui/{os.getuid()}/job.off"]
    assert select_ops._supervisor_argv({"PATH": str(tmp_path)}) == [sys.executable, "-m", "mpclaude.session_supervisor"]
    assert select_ops._supervisor_argv({"CLAUDE_SELECT_SUPERVISOR": "/opt/sup --x"}) == ["/opt/sup", "--x"]

def test_enter_session_runs_supervisor_with_proxy_env_and_holds_failures(tmp_path):
    claude = tmp_path / "claude"
    claude.mkdir()
    (claude / "settings.json").write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://gw", "ANTHROPIC_API_KEY": "k"}}))
    runner = FakeTmux({"display-message": "@5\n", "list-windows": "0\t@1\n"})
    ctx = _ctx(tmp_path, runner)
    seen: dict = {}

    def run(argv, env, cwd):
        seen.update(argv=list(argv), env=dict(env), cwd=cwd)
        return 3

    held: list[int] = []
    env = {"CLAUDE_SELECT_SUPERVISOR": "/opt/sup --flag", "ANTHROPIC_API_KEY": "mine", "TMUX_PANE": "%9",
           "PATH": "/usr/bin"}
    assert enter_session(ctx, str(tmp_path), "resume", U(1), env=env, run=run,
                         read_line=lambda: held.append(1) or "") == 0
    assert seen["argv"] == ["/opt/sup", "--flag", "enter", "--cwd", str(tmp_path), "--mode", "resume",
                            "--session-id", U(1)]
    assert seen["env"]["ANTHROPIC_BASE_URL"] == "http://gw" and seen["env"]["ANTHROPIC_API_KEY"] == "mine"
    assert held == [1] and ["select-window", "-t", "=code:menu"] in runner.commands()
    assert enter_session(ctx, "/missing", "bogus", env={"PATH": "/usr/bin"}, run=run, read_line=lambda: "") == 0


def test_backend_lists_through_in_process_producers(tmp_path, monkeypatch):
    claude, work, _ = _session_store(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.delenv("CLAUDE_SELECT_SOCKET_PATH", raising=False)
    runner = FakeTmux({"list-windows": lambda argv: (
        f"1\tolder\t{work}\t{U(1)}\t1\t1\t\t\n2\tmenu\t\t\t0\t0\t1\t\n" if "#{window_bell_flag}" in argv[-1]
        else f"1\t{U(1)}\n")})
    backend = Backend("/opt/fake/claude-select", tmux_bin="/usr/bin/false", tmux_sock="mp-test-fake",
                      claude_dir=str(claude), runner=runner)
    windows = backend.list_windows()
    assert [(w.index, w.title, w.bell, w.active) for w in windows] == [("1", "older", True, True)]
    sessions = backend.list_sessions(work)
    assert sessions[-1].action == "WIN" and sessions[-1].win_index == "1"
    assert backend.mkdir(str(tmp_path), "a/b")[0] is False and backend.mkdir(str(tmp_path), "new")[0] is True
    (tmp_path / "new" / "x").mkdir()
    assert backend.rmdir(str(tmp_path / "new")) == (False, "目录非空，已拒绝删除")
    assert backend.check_reload_syntax("") is True
    bad = tmp_path / "bad.py"
    bad.write_text("def broken(:\n")
    assert backend.check_reload_syntax(str(bad)) is False


def test_list_projects_aggregates_claude_modes_agy_and_codex_with_isolation(tmp_path):
    import sqlite3

    home = tmp_path / "home"
    claude = home / ".claude"
    proj_both = tmp_path / "proj-both"
    proj_direct_only = tmp_path / "proj-direct-only"
    proj_codex_only = tmp_path / "proj-codex-only"
    for d in (home, proj_both, proj_direct_only, proj_codex_only):
        d.mkdir(parents=True, exist_ok=True)

    # Seed Claude transcripts for proj_both (gateway + direct) and proj_direct_only (direct only).
    _write(claude / "projects" / mangle_project_path(str(proj_both)) / f"{U(1)}.jsonl",
           [json.dumps({"cwd": str(proj_both)}).encode(), AI("GW Session")])
    _write(claude / "projects" / mangle_project_path(str(proj_direct_only)) / f"{U(2)}.jsonl",
           [json.dumps({"cwd": str(proj_direct_only)}).encode(), AI("Direct Only Session")])
    from mpclaude.direct_agents import record_launch_mode
    record_launch_mode("claude-gw", str(proj_both), U(1), home=home)
    record_launch_mode("claude-direct", str(proj_both), home=home)
    record_launch_mode("claude-direct", str(proj_direct_only), U(2), home=home)

    # Seed AGY DB for proj_both and Codex DB for proj_codex_only.
    agy_root = home / ".gemini" / "antigravity-cli"
    agy_root.mkdir(parents=True)
    a_conn = sqlite3.connect(str(agy_root / "conversation_summaries.db"))
    a_conn.execute(
        "CREATE TABLE conversation_summaries "
        "(conversation_id text, title text, step_count integer, last_modified_time text, "
        "workspace_uris text, parent_conversation_id text, app_data_dir text)"
    )
    a_conn.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("agy-both-1", "AGY Dual Task", 25, "2026-12-09T12:00:00+00:00",
         json.dumps([f"file://{proj_both}"]), "", "antigravity-cli"),
    )
    a_conn.commit()
    a_conn.close()

    codex_root = home / ".codex"
    codex_root.mkdir(parents=True)
    c_conn = sqlite3.connect(str(codex_root / "state_5.sqlite"))
    c_conn.execute(
        "CREATE TABLE threads (id text PRIMARY KEY, cwd text, name text, title text, preview text, updated_at integer, archived integer)"
    )
    c_conn.execute(
        "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("codex-solo-1", str(proj_codex_only), "Codex Solo Thread", "", "", 1_796_900_000, 0),
    )
    c_conn.commit()
    c_conn.close()

    projects = list_projects(claude, include_direct=True, home=home, now=1_797_000_000)
    by_cwd = {os.path.realpath(p.cwd): p for p in projects}
    assert by_cwd[os.path.realpath(proj_both)].clients == ("claude-gw", "claude-direct", "agy")
    assert by_cwd[os.path.realpath(proj_direct_only)].clients == ("claude-direct",)
    assert by_cwd[os.path.realpath(proj_codex_only)].clients == ("codex",)

    # list_sessions surfaces ledger claude-direct mode and detects open @direct_sid AGY windows.
    sessions = list_sessions(
        TitleResolver(claude), str(proj_both), {U(1): ("1", "claude-gw"), "agy-both-1": ("4", "agy")},
        include_direct=True, home=home, now=1_797_000_000,
    )
    by_sid = {s.sid: s for s in sessions}
    assert by_sid[U(1)].is_open and by_sid[U(1)].mode == "claude-gw"
    assert by_sid["agy-both-1"].is_open and by_sid["agy-both-1"].action == "WIN" and by_sid["agy-both-1"].win_index == "4"
    direct_only_sessions = list_sessions(TitleResolver(claude), str(proj_direct_only), {}, include_direct=True, home=home)
    assert direct_only_sessions[0].mode == "claude-direct"

    # attach_open_windows binds multiple open windows per project with distinct client modes.
    wins = [
        WindowInfo("1", "gw", str(proj_both), U(1), False, True, "GW"),
        WindowInfo("2", "dc", str(proj_both), "", False, False, "DC", tool="direct-claude"),
        WindowInfo("3", "ag", str(proj_both), "", False, False, "AG", tool="direct-agy"),
    ]
    attached = attach_open_windows([by_cwd[os.path.realpath(proj_both)]], wins)[0]
    assert [(t.index, t.mode) for t in attached.open_windows] == [("1", "claude-gw"), ("2", "claude-direct"), ("3", "agy")]
    assert attached.open_win == "1"


def test_plan_name_updates_protects_non_claude_tools_and_deduplicates_claimed_sids(tmp_path):
    claude = tmp_path / "claude"
    proj = tmp_path / "work"
    proj.mkdir()
    sid1, sid2 = str(uuid.uuid4()), str(uuid.uuid4())
    p1 = _write(claude / "projects" / mangle_project_path(str(proj)) / f"{sid1}.jsonl",
                [json.dumps({"cwd": str(proj)}).encode(), AI("First Session")])
    p2 = _write(claude / "projects" / mangle_project_path(str(proj)) / f"{sid2}.jsonl",
                [json.dumps({"cwd": str(proj)}).encode(), AI("Second Session")])
    os.utime(p1, (1_700_000_200, 1_700_000_200))
    os.utime(p2, (1_700_000_100, 1_700_000_100))
    resolver = TitleResolver(claude)
    token1 = resolver.gate(sid1)[1]

    rows = [
        ["1", sid1, "First Session", str(proj), "Firs", "t Se", "Firs", "t Se", token1, ""],
        ["2", "", "direct-work", str(proj), "", "", "", "", "", "direct-claude"],
        ["3", "", "agy-work", str(proj), "", "", "", "", "", "direct-agy"],
        ["4", "", "codex-work", str(proj), "", "", "", "", "", "direct-codex"],
    ]
    updates = plan_name_updates(rows, resolver)
    # Window #2 (direct-claude) claims sid2 instead of stealing sid1 already owned by window #1.
    assert ("setsid", "2", sid2) in updates
    assert ("rename", "2", "Second Session") in updates
    # Windows #3 (agy) and #4 (codex) are NEVER renamed to Claude titles or assigned @sid,
    # while still receiving two-row tab halves for their own window names.
    assert not any(u[0] in ("rename", "setsid") and u[1] in ("3", "4") for u in updates)
    assert any(u[:3] == ("setopt", "3", "@a0") for u in updates)
    assert any(u[:3] == ("setopt", "4", "@a0") for u in updates)


# ── Real tmux on a private socket ────────────────────────────────────────────


requires_tmux = pytest.mark.skipif(TMUX is None, reason="tmux not installed")


class PrivateTmux:
    """A private tmux server plus the environment the CLI under test runs with."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.sock = "mp-test-" + uuid.uuid4().hex[:10]
        assert self.sock != "claude"
        for sub in ("tmux", "home", "run", "state"):
            (root / sub).mkdir(mode=0o700)
        (root / "empty.conf").write_text("set -g status 2\n")
        self.env = {
            "PATH": os.environ.get("PATH", os.defpath), "HOME": str(root / "home"), "TMUX_TMPDIR": str(root / "tmux"),
            "TERM": "xterm-256color", "LC_ALL": "en_US.UTF-8", "SHELL": "/bin/zsh",
            "PYTHONPATH": os.pathsep.join((str(PACKAGE_SRC), str(CORE_SRC))), "PYTHONDONTWRITEBYTECODE": "1",
            "CLAUDE_SELECT_TMUX_SOCK": self.sock, "CLAUDE_SELECT_TMUX_BIN": TMUX or "tmux",
            "CLAUDE_SELECT_RUNTIME_DIR": str(root / "run"), "MPCLAUDE_STATE_DIR": str(root / "state"),
            "CLAUDE_CONFIG_DIR": str(root / "home" / ".claude"), "CLAUDE_SELECT_TOOLS_FILE": str(root / "tools.txt"),
            "CLAUDE_SELECT_TMUX_CONF": str(root / "empty.conf"), "CLAUDE_SELECT_TEST_SHELL": "1",
            "CLAUDE_SELECT_UI": "fzf",
        }
        self.argv = [TMUX or "tmux", "-L", self.sock]
        self.run("-f", str(root / "empty.conf"), "new-session", "-d", "-x", "140", "-y", "40", "-s", "code", "-n",
                 "menu", "--", "/bin/sleep", "600")
        self.server_pid = int(self.run("display-message", "-p", "#{pid}").strip())

    def run(self, *args: str, check: bool = True) -> str:
        cp = subprocess.run(self.argv + list(args), env=self.env, capture_output=True, text=True, timeout=10)
        if check and cp.returncode != 0:
            raise AssertionError(f"tmux {args!r} rc={cp.returncode}: {cp.stderr.strip()}")
        return cp.stdout

    def cli(self, *args: str, extra: dict[str, str] | None = None, timeout: float = 20) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "mpclaude", *args], env=dict(self.env, **(extra or {})),
                              capture_output=True, text=True, timeout=timeout)

    def windows(self, fmt: str = "#{window_name}") -> list[str]:
        return self.run("list-windows", "-t", "=code:", "-F", fmt, check=False).splitlines()

    def option(self, target: str, name: str) -> str:
        return self.run("show-options", "-wqv", "-t", target, name, check=False).strip()

    def close(self) -> None:
        subprocess.run(self.argv + ["kill-server"], env=self.env, capture_output=True, timeout=10)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(self.server_pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)


@pytest.fixture
def tm():
    with tempfile.TemporaryDirectory(prefix="mpt-", dir="/tmp") as directory:
        server = PrivateTmux(Path(directory).resolve())
        try:
            yield server
        finally:
            server.close()


def until(predicate: Callable[[], object], what: str, timeout: float = 8.0) -> object:
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.05)


@contextlib.contextmanager
def pty_client(argv: Sequence[str], env: dict[str, str], cols: int = 140, rows: int = 40) -> Iterator[int]:
    fd, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    proc = subprocess.Popen(list(argv), stdin=slave, stdout=slave, stderr=slave, env=env, start_new_session=True)
    os.close(slave)
    pid = proc.pid
    stop = threading.Event()

    def drain() -> None:
        while not stop.is_set():
            try:
                if not os.read(fd, 65536):
                    return
            except OSError:
                return

    threading.Thread(target=drain, daemon=True).start()
    try:
        yield pid
    finally:
        stop.set()
        with contextlib.suppress(OSError):
            os.close(fd)
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def client_name(tm: PrivateTmux, pid: int) -> str:
    def find() -> str:
        for line in tm.run("list-clients", "-F", "#{client_name}\t#{client_pid}", check=False).splitlines():
            name, _, cpid = line.partition("\t")
            if cpid == str(pid):
                return name
        return ""
    return str(until(find, f"client pid {pid} attached"))


def session_of(tm: PrivateTmux, name: str) -> str:
    return tm.run("display-message", "-t", name, "-p", "#{client_session}", check=False).strip()


@requires_tmux
def test_open_tool_window_lifecycle(tm):
    repo = tm.root / "repo"
    (repo / "bin").mkdir(parents=True)
    fake = repo / "bin" / "fake"
    fake.write_text('#!/bin/sh\necho "fake tool spoke (mode=$1)"\n[ "$1" = fail ] && exit 42\nexit 0\n')
    fake.chmod(0o700)
    _registry(tm.root, tm.root / "home")
    tm.env["CLAUDE_SELECT_REPO"] = str(repo)
    tm.run("set-environment", "-g", "COLUMNS", "75")
    tm.run("set-environment", "-g", "LINES", "28")
    assert tm.cli("--action", "tool", "failer").returncode == 0
    pane = until(lambda: "rc=42" in (t := tm.run("capture-pane", "-p", "-t", "=code:failer", check=False)) and t,
                 "failure banner")
    assert "fake tool spoke (mode=fail)" in pane and "[failer 异常退出 rc=42]" in pane and "按回车关闭" in pane
    assert tm.option("=code:failer", "@tool") == "failer"
    assert tm.cli("--action", "tool", "okay").returncode == 0
    until(lambda: "okay" not in tm.windows(), "successful tool window closes")
    tm.cli("--action", "tool", "piped")
    until(lambda: (tm.root / "dir with space" / "out.txt").is_file(), "piped tool output")
    assert (tm.root / "dir with space" / "out.txt").read_text().strip() == "a+b"
    tm.cli("--action", "tool", "envtool")
    env_out = until(lambda: (tm.root / "env.out").is_file() and (tm.root / "env.out").read_text(), "env dump")
    names = {line.split("=", 1)[0] for line in str(env_out).splitlines()}
    assert not {"COLUMNS", "LINES", "REPO"} & names
    tm.cli("--action", "tool", "nodir")
    until(lambda: "[nodir 异常退出 rc=" in tm.run("capture-pane", "-p", "-t", "=code:nodir", check=False),
          "missing directory holds the window")
    claude_idx = tm.run("new-window", "-d", "-P", "-F", "#{window_index}", "-t", "=code:", "-n", "sleeper", "--",
                        "/bin/sleep", "60").strip()
    tm.run("set-option", "-w", "-t", f"=code:{claude_idx}", "@proj", str(tm.root))
    tm.cli("--action", "tool", "sleeper")
    assert tm.windows().count("sleeper") == 2
    tm.cli("--action", "tool", "sleeper")
    assert tm.windows().count("sleeper") == 2
    assert tm.run("display-message", "-p", "-t", "=code:", "#{window_name}|#{@tool}").strip() == "sleeper|sleeper"
    tm.run("new-window", "-d", "-t", "=code:", "-n", "legacy", "--", "/bin/sleep", "60")
    tm.cli("--action", "tool", "legacy")
    assert tm.windows().count("legacy") == 1
    before = len(tm.windows())
    assert tm.cli("--action", "tool", "nosuch").returncode == 1
    assert len(tm.windows()) == before


@requires_tmux
def test_killwin_protects_menu_and_launcher_and_keeps_session_alive(tm):
    assert tm.cli("--action", "killwin", "0").returncode == 1
    work = tm.run("new-window", "-d", "-P", "-F", "#{window_index}", "-t", "=code:", "-n", "work", "--",
                  "/bin/sleep", "60").strip()
    tm.run("kill-window", "-t", "=code:menu")
    tm.env["CLAUDE_SELECT_SELF"] = str(_sleeper_self(tm.root))
    assert tm.cli("--action", "killwin", work).returncode == 0
    rows = tm.windows("#{window_index}\t#{@launcher}")
    assert len(rows) == 1 and rows[0].endswith("\t1")
    assert tm.cli("--action", "killwin", rows[0].split("\t")[0]).returncode != 0
    tm.run("rename-window", "-t", f"=code:{rows[0].split(chr(9))[0]}", "renamed-launcher")
    assert tm.cli("--action", "killwin", rows[0].split("\t")[0]).returncode != 0
    (tm.root / "tools.txt").write_text(f"demo | Demo | {tm.root} | sleep 60\n")
    assert tm.cli("--action", "tool", "demo").returncode == 0
    assert tm.windows("#{window_name}\t#{@launcher}") == ["demo\t"]


def _sleeper_self(root: Path) -> Path:
    script = root / "fake-select"
    script.write_text("#!/bin/sh\nexec /bin/sleep 120\n")
    script.chmod(0o700)
    return script


@requires_tmux
def test_open_new_and_resume_windows_run_the_supervisor(tm):
    record = tm.root / "supervisor-calls"
    record.mkdir()
    supervisor = tm.root / "supervisor"
    supervisor.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {record}/$$.argv\nsleep 3\n')
    supervisor.chmod(0o700)
    tm.env["CLAUDE_SELECT_SUPERVISOR"] = str(supervisor)
    project = tm.root / "my project"
    project.mkdir()
    tm.run("set-environment", "-g", "CLAUDE_SELECT_SUPERVISOR", str(supervisor))
    assert tm.cli("--action", "new", str(project)).returncode == 0
    assert tm.cli("--action", "resume", U(7), str(project)).returncode == 0
    names = tm.windows("#{window_name}\t#{@proj}\t#{@sid}")
    assert f"my_project\t{project}\t" in names and f"my_project-2\t{project}\t{U(7)}" in names
    calls = until(lambda: len(found := sorted(p.read_text() for p in record.glob("*.argv"))) == 2 and found,
                  "supervisor invocations")
    assert sorted(calls) == sorted([f"enter\n--cwd\n{project}\n--mode\nnew\n",
                                    f"enter\n--cwd\n{project}\n--mode\nresume\n--session-id\n{U(7)}\n"])
    assert tm.cli("--action", "new", str(tm.root / "missing")).returncode == 1
    assert tm.cli("--action", "resume", "-bad", str(project)).returncode == 1


@requires_tmux
def test_sync_renames_windows_and_pads_halves_to_tmux_width(tm):
    sid = str(uuid.uuid4())
    work = tm.root / "work"
    work.mkdir()
    _write(tm.root / "home" / ".claude" / "projects" / mangle_project_path(str(work)) / f"{sid}.jsonl",
           [json.dumps({"cwd": str(work)}).encode(), AI("编译脚本自动构建工具集;")])
    idx = tm.run("new-window", "-d", "-P", "-F", "#{window_index}", "-t", "=code:", "-n", "work", "--",
                 "/bin/sleep", "60").strip()
    tm.run("set-option", "-w", "-t", f"=code:{idx}", "@sid", sid)
    tm.run("set-option", "-w", "-t", f"=code:{idx}", "@proj", str(work))
    assert tm.cli("--sync").returncode == 0
    assert tm.run("display-message", "-p", "-t", f"=code:{idx}", "#{window_name}").strip() == "编译脚本自动构建工具集;"
    widths = tm.run("display-message", "-p", "-t", f"=code:{idx}", "#{w:@a0}|#{w:@a1}|#{w:@i0}|#{w:@i1}").strip()
    assert widths == "12|12|4|4"
    for sample in ("한글 é ＃", "🙂ab", "ｆｕｌｌ"):
        tm.run("set-option", "-w", "-t", f"=code:{idx}", "@probe", sample)
        assert int(tm.run("display-message", "-p", "-t", f"=code:{idx}", "#{w:@probe}")) == display_width(sample)
    assert tm.option(f"=code:{idx}", "@tmt")
    tm.run("rename-window", "-t", f"=code:{idx}", "manual")
    tm.cli("--sync")
    assert tm.run("display-message", "-p", "-t", f"=code:{idx}", "#{window_name}").strip() == "manual"


@requires_tmux
def test_shell_toggle_back_and_exit_for_a_plain_client(tm):
    with pty_client([TMUX, "-L", tm.sock, "attach-session", "-t", "code"], tm.env) as pid:
        name = client_name(tm, pid)
        assert tm.cli("--toggle-shell", name).returncode == 0
        assert session_of(tm, name) == "shell"
        assert tm.run("show-options", "-qv", "-t", "=shell:", "status").strip() == "2"
        row0 = tm.run("display-message", "-t", "=shell:", "-p", "#{E:status-format[0]}")
        row1 = tm.run("display-message", "-t", "=shell:", "-p", "#{E:status-format[1]}")
        assert "▾ 收起 Shell" in row0 and "独立 Shell" in row0 and "Ctrl-B s" in row1
        assert "range=" not in row0 and "range=" not in row1
        assert tm.cli("--toggle-shell", name).returncode == 0
        assert session_of(tm, name) == "code"
        tm.cli("--toggle-shell", name)
        assert tm.cli("--shell-back", name).returncode == 0
        assert session_of(tm, name) == "code"
        assert tm.cli("--shell-back", name).returncode == 0 and session_of(tm, name) == "code"
        tm.cli("--toggle-shell", name)
        until(lambda: session_of(tm, name) == "shell", "back in shell")
        time.sleep(0.5)
        tm.run("send-keys", "-t", "=shell:", "exit", "Enter")
        until(lambda: session_of(tm, name) == "code", "exit returns the client to code")
        until(lambda: "shell" not in tm.run("list-sessions", "-F", "#{session_name}").split(), "shell destroyed")


@requires_tmux
def test_direct_shell_client_detaches_on_exit_instead_of_moving_to_code(tm):
    with pty_client([sys.executable, "-m", "mpclaude", "--shell"], tm.env, cols=100, rows=14) as pid:
        client_name(tm, pid)
        time.sleep(0.5)
        tm.run("send-keys", "-t", "=shell:", "exit", "Enter")
        until(lambda: str(pid) not in tm.run("list-clients", "-F", "#{client_pid}", check=False).split(),
              "direct client detaches")
        assert tm.run("list-clients", "-t", "=code", "-F", "#{client_pid}", check=False).strip() == ""


@requires_tmux
def test_web_main_asks_its_page_and_falls_back_when_unreachable(tm, panel_key):
    mock = PanelMock(KEY.encode())
    try:
        env = dict(tm.env, CLAUDE_SELECT_CLIENT_ROLE="web-main", CLAUDE_SELECT_WEB_URL=mock.url,
                   CLAUDE_SELECT_WEB_KEY=str(panel_key))
        with pty_client([sys.executable, "-m", "mpclaude", "--tmux"], env) as pid:
            name = client_name(tm, pid)
            assert tm.run("show-options", "-sv", "@cs_web_main").strip().endswith(f" {pid}")
            assert "CLAUDE_SELECT_CLIENT_ROLE" not in tm.run("show-environment", "-g", check=False)
            assert tm.cli("--toggle-shell", name).returncode == 0
            assert mock.calls[-1][1:3] == ({"action": "toggle", "client_pid": pid}, True)
            assert session_of(tm, name) == "code"
            assert tm.cli("--action", "shell", extra={"CLAUDE_SELECT_CLIENT": name}).returncode == 0
            assert mock.calls[-1][1] == {"action": "open", "client_pid": pid} and session_of(tm, name) == "code"
            mock.status = 404
            assert tm.cli("--toggle-shell", name).returncode == 0
            until(lambda: session_of(tm, name) == "shell", "404 falls back to switching")
    finally:
        mock.close()


@requires_tmux
def test_web_split_only_collapses_its_panel_and_never_switches(tm, panel_key):
    mock = PanelMock(KEY.encode())
    try:
        env = dict(tm.env, CLAUDE_SELECT_CLIENT_ROLE="web-split", CLAUDE_SELECT_WEB_URL=mock.url,
                   CLAUDE_SELECT_WEB_KEY=str(panel_key))
        with pty_client([sys.executable, "-m", "mpclaude", "--shell"], env, cols=100, rows=14) as pid:
            name = client_name(tm, pid)
            assert tm.cli("--shell-back", name).returncode == 0
            assert tm.cli("--toggle-shell", name).returncode == 0
            assert [c[1] for c in mock.calls] == [{"action": "close", "client_pid": pid}] * 2
            assert all(c[2] for c in mock.calls) and session_of(tm, name) == "shell"
            mock.status = 500
            assert tm.cli("--shell-back", name).returncode == 0 and session_of(tm, name) == "shell"
            until(lambda: "点独立 Shell 栏右侧" in tm.run("show-messages", check=False), "manual hint shown")
    finally:
        mock.close()


@requires_tmux
def test_web_split_never_mirrors_code_when_client_env_is_omitted(tm, panel_key):
    mock = PanelMock(KEY.encode())
    supervisor = tm.root / "supervisor"
    supervisor.write_text("#!/bin/sh\nsleep 30\n")
    supervisor.chmod(0o700)
    project = tm.root / "proj"
    project.mkdir()
    tm.run("set-environment", "-g", "CLAUDE_SELECT_SUPERVISOR", str(supervisor))
    try:
        main_env = dict(tm.env, CLAUDE_SELECT_CLIENT_ROLE="web-main", CLAUDE_SELECT_WEB_URL=mock.url,
                        CLAUDE_SELECT_WEB_KEY=str(panel_key))
        split_env = dict(tm.env, CLAUDE_SELECT_CLIENT_ROLE="web-split", CLAUDE_SELECT_WEB_URL=mock.url,
                         CLAUDE_SELECT_WEB_KEY=str(panel_key))
        with pty_client([sys.executable, "-m", "mpclaude", "--tmux"], main_env) as main_pid:
            main_name = client_name(tm, main_pid)
            with pty_client([sys.executable, "-m", "mpclaude", "--shell"], split_env, cols=100, rows=14) as split_pid:
                split_name = client_name(tm, split_pid)
                shell_pane = tm.run("list-panes", "-t", "=shell", "-F", "#{pane_id}").splitlines()[0].strip()
                # Make web-split the most recently active client on the server.
                tm.run("refresh-client", "-t", split_name)
                assert tm.run("display-message", "-p", "#{client_name}").strip() == split_name
                # Direct CLI `--action resume` inside the split shell (TMUX_PANE set, CLAUDE_SELECT_CLIENT unset):
                # must open the window in =code while leaving web-split open and attached to =shell.
                assert tm.cli("--action", "resume", U(9), str(project),
                              extra={"TMUX_PANE": shell_pane, "CLAUDE_SELECT_SUPERVISOR": str(supervisor)}).returncode == 0
                assert session_of(tm, split_name) == "shell" and session_of(tm, main_name) == "code"
                assert mock.calls == []
                # Headless/external `--action` (neither CLAUDE_SELECT_CLIENT nor TMUX_PANE) while web-split is active:
                assert tm.cli("--action", "new", str(project),
                              extra={"CLAUDE_SELECT_SUPERVISOR": str(supervisor)}).returncode == 0
                assert tm.cli("--action", "win", "1").returncode == 0
                assert session_of(tm, split_name) == "shell" and mock.calls == []
                # Explicit popup menu pick from web-split still collapses the panel and never switches sessions.
                assert tm.cli("--action", "win", "1",
                              extra={"CLAUDE_SELECT_CLIENT": split_name, "TMUX_PANE": shell_pane}).returncode == 0
                assert session_of(tm, split_name) == "shell"
                assert [c[1] for c in mock.calls] == [{"action": "close", "client_pid": split_pid}]
                # `--shell-back`, `--toggle-shell`, and `--action shell` with omitted client respect web-split.
                assert tm.cli("--shell-back", extra={"TMUX_PANE": shell_pane}).returncode == 0
                assert tm.cli("--toggle-shell", extra={"TMUX_PANE": shell_pane}).returncode == 0
                assert tm.cli("--action", "shell", extra={"TMUX_PANE": shell_pane}).returncode == 0
                assert session_of(tm, split_name) == "shell"
                assert [c[1] for c in mock.calls] == [{"action": "close", "client_pid": split_pid}] * 3
    finally:
        mock.close()


@requires_tmux
def test_omitted_client_switches_plain_client_and_notifies_web_main(tm, panel_key):
    win_idx = tm.windows("#{window_index}")[0]
    with pty_client([TMUX, "-L", tm.sock, "attach-session", "-t", "code"], tm.env) as plain_pid:
        plain_name = client_name(tm, plain_pid)
        assert tm.cli("--toggle-shell", plain_name).returncode == 0
        assert session_of(tm, plain_name) == "shell"
        shell_pane = tm.run("list-panes", "-t", "=shell", "-F", "#{pane_id}").splitlines()[0].strip()
        assert tm.cli("--action", "win", win_idx, extra={"TMUX_PANE": shell_pane}).returncode == 0
        assert session_of(tm, plain_name) == "code"
    mock = PanelMock(KEY.encode())
    try:
        main_env = dict(tm.env, CLAUDE_SELECT_CLIENT_ROLE="web-main", CLAUDE_SELECT_WEB_URL=mock.url,
                        CLAUDE_SELECT_WEB_KEY=str(panel_key))
        with pty_client([sys.executable, "-m", "mpclaude", "--tmux"], main_env) as main_pid:
            main_name = client_name(tm, main_pid)
            assert tm.cli("--action", "shell").returncode == 0
            assert mock.calls[-1][1] == {"action": "open", "client_pid": main_pid}
            assert session_of(tm, main_name) == "code"
    finally:
        mock.close()


@requires_tmux
def test_popup_toggles_per_client_session_and_close_popup(tm):
    tm.env["CLAUDE_SELECT_SELF"] = str(_sleeper_self(tm.root))

    def menu_panes(session: str) -> int:
        listing = tm.run("list-panes", "-s", "-t", f"={session}", "-F", "#{pane_id}\t#{@menu_pane}", check=False)
        return sum(line.endswith("\t1") for line in listing.splitlines())

    with pty_client([TMUX, "-L", tm.sock, "attach-session", "-t", "code"], tm.env) as pid:
        name = client_name(tm, pid)
        assert tm.cli("--popup", name).returncode == 0
        assert menu_panes("code") == 1
        assert tm.cli("--popup", name).returncode == 0
        assert menu_panes("code") == 0
        tm.cli("--popup", name)
        assert tm.cli("--close-popup").returncode == 0 and menu_panes("code") == 0
        tm.cli("--popup", name)
        tm.cli("--toggle-shell", name)
        assert menu_panes("code") == 0 and session_of(tm, name) == "shell"
        tm.cli("--popup", name)
        assert menu_panes("shell") == 1 and menu_panes("code") == 0
        tm.cli("--popup", name)
        assert menu_panes("shell") == 0


@requires_tmux
def test_cli_watch_is_single_instance_per_server(tm):
    sleeper = subprocess.Popen(["/bin/sleep", "30"])
    try:
        first = subprocess.Popen([sys.executable, "-m", "mpclaude", "--watch", str(sleeper.pid)], env=tm.env,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        until(lambda: list((tm.root / "run").glob("cs-watch-*.lock/pid")), "watch lock created")
        second = tm.cli("--watch", str(sleeper.pid), timeout=10)
        assert second.returncode == 0 and first.poll() is None
        sleeper.terminate()
        sleeper.wait(timeout=5)
        assert first.wait(timeout=10) == 0
        assert not list((tm.root / "run").glob("cs-watch-*.lock"))
    finally:
        if sleeper.poll() is None:
            sleeper.kill()


@requires_tmux
def test_list_and_sessions_output_from_live_server(tm):
    tm.run("new-window", "-d", "-t", "=code:", "-n", "busy", "--", "/bin/sh", "-c", "printf '\\a'; sleep 60")
    out = tm.cli("--list", str(tm.root)).stdout.splitlines()
    actions = [line.split("\t")[0] for line in out]
    assert actions[0] == "HEAD" and "WIN" in actions and "SHELL" in actions and "MKDIR" in actions
    assert not any(line.startswith("WIN\t0\t") for line in out)
    sessions = tm.cli("--sessions", str(tm.root)).stdout.splitlines()
    assert [s.split("\t")[0] for s in sessions] == ["HEAD", "NEW", "BACK", "HEAD"]
    running = tm.cli("--data", "running").stdout.splitlines()
    assert running[0].split("\t")[:2] == ["0", "menu"] and len(running[0].split("\t")) == 8


@requires_tmux
@pytest.mark.skipif(shutil.which("fzf") is None, reason="fzf not installed")
def test_fzf_fallback_navigates_inside_one_fzf_confirms_ctrl_x_and_esc_returns(tm):
    home = tm.root / "home"
    marker = home / "CHILD-DIR" / "DEEP-MARKER"
    marker.mkdir(parents=True)
    script = f'{shlex.quote(sys.executable)} -m mpclaude --switch; echo "SWITCH-DONE rc=$?"; exec /bin/sleep 60'
    tm.run("respawn-pane", "-k", "-t", "=code:menu", "--", "/bin/sh", "-c", script)

    def screen() -> str:
        return tm.run("capture-pane", "-p", "-t", "=code:menu", check=False)

    until(lambda: "claude ▸" in screen() and f"文件夹 · {home} " in screen(), "fzf picker painted", timeout=15)
    assert tm.run("show-options", "-qv", "-t", "=code:", "@claude-select-fzf", check=False).strip() == ""
    tm.run("send-keys", "-t", "=code:menu", "-l", "CHILD-DIR")
    until(lambda: "📁 CHILD-DIR/" in screen() and "1/" in screen(), "query filtered")
    tm.run("send-keys", "-t", "=code:menu", "Enter")
    until(lambda: f"文件夹 · {home / 'CHILD-DIR'} " in screen() and "DEEP-MARKER/" in screen(),
          "navigated into the child folder", timeout=15)
    tm.run("send-keys", "-t", "=code:menu", "-l", "DEEP-MARKER")
    until(lambda: "1/" in screen(), "query filtered to the empty folder")
    tm.run("send-keys", "-t", "=code:menu", "C-x")
    until(lambda: "删除空文件夹?" in screen(), "Ctrl-X confirmation prompt")
    assert marker.is_dir()
    tm.run("send-keys", "-t", "=code:menu", "y", "Enter")
    until(lambda: not marker.exists(), "confirmed removal")
    until(lambda: "claude ▸" in screen(), "fzf restored after the prompt")
    tm.run("send-keys", "-t", "=code:menu", "Escape")
    until(lambda: "SWITCH-DONE rc=0" in screen(), "Esc returns from --switch", timeout=15)


@requires_tmux
@pytest.mark.skipif(shutil.which("fzf") is None, reason="fzf not installed")
def test_fzf_menu_publishes_its_refresh_socket(tm):
    script = f'exec {shlex.quote(sys.executable)} -m mpclaude --menu'
    tm.run("respawn-pane", "-k", "-t", "=code:menu", "--", "/bin/sh", "-c", script)
    endpoint = until(lambda: tm.run("show-options", "-qv", "-t", "=code:", "@claude-select-fzf",
                                    check=False).strip(), "menu published @claude-select-fzf", timeout=15)
    path = Path(str(endpoint))
    until(lambda: path.exists() and stat.S_ISSOCK(path.stat().st_mode), "fzf listen socket")
    assert path.parent.parent == tm.root / "run"
