"""Hook scripts: kill guard decisions over the legacy corpus, explain-hook ticket exchange."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from mpclaude import explain_hook, kill_guard

PYTHONPATH = os.pathsep.join(entry for entry in sys.path if entry and Path(entry).is_dir())

DENY = [
    ('incident', 'pkill -f "server.py.*" -P 0', 'Bash(pkill -f*)'),
    ('pkill -f', 'pkill -f node_server', 'Bash(pkill -f*)'),
    ('pkill -fl', 'pkill -fl node_server', 'Bash(pkill -f*)'),
    ('pkill -9 -f', 'pkill -9 -f node_server', 'Bash(pkill * -f*)'),
    ('pkill -u alice -f', 'pkill -u alice -f node_server', 'Bash(pkill * -f*)'),
    ('pkill -9f (combined)', 'pkill -9f node_server', None),
    ('pkill -lf (combined)', 'pkill -lf node_server', None),
    ('pkill --full', 'pkill --full node_server', None),
    ('sudo -n pkill -f', 'sudo -n pkill -f node_server', 'Bash(pkill -f*)'),
    ('echo $(pkill -f)', 'echo $(pkill -f node_server)', 'Bash(pkill -f*)'),
    ('pkill regex', "pkill 'py.*'", None),
    ('pkill short', 'pkill ab', None),
    ('pkill -x with metachar', 'pkill -x "my.app"', None),
    ('pkill without pattern', 'pkill -u alice', None),
    ('pkill option after pattern', 'pkill node_server -P 0', None),
    ('pgrep option after pattern', 'pgrep -f "a" -P 0', None),
    ('pgrep trap inside $( )', 'echo $(pgrep -f abc -P 0)', None),
    ('killall -m', "killall -m 'py.*'", 'Bash(killall -m *)'),
    ('killall -9 -m', 'killall -9 -m py', 'Bash(killall * -m *)'),
    ('killall --regexp', 'killall --regexp py', 'Bash(killall --regexp *)'),
    ('killall -u alice --regexp', 'killall -u alice --regexp py', 'Bash(killall * --regexp *)'),
    ('killall -vm (cluster)', 'killall -vm py', None),
    ('killall -u alice without a name', 'killall -u alice', None),
    ('killall -9 -u alice', 'killall -9 -u alice', None),
    ('killall -u alice -TERM', 'killall -u alice -TERM', None),
    ('killall -qu alice (cluster)', 'killall -qu alice', None),
    ('killall -t ttys000', 'killall -t ttys000', None),
    ('killall -u alice --', 'killall -u alice --', None),
    ('kill -9 -1', 'kill -9 -1', 'Bash(kill * -1)'),
    ('kill -s KILL -1', 'kill -s KILL -1', 'Bash(kill * -1)'),
    ('kill -- -1', 'kill -- -1', 'Bash(kill * -1)'),
    ('kill 0', 'kill 0', 'Bash(kill 0 *)'),
    ('kill 0 123', 'kill 0 123', 'Bash(kill 0 *)'),
    ('kill -9 0', 'kill -9 0', None),
    ('kill -9 -1 123', 'kill -9 -1 123', None),
    ('kill $(pgrep -f)', 'kill $(pgrep -f zzz_kg_none)', None),
    ('kill `pgrep -f`', 'kill `pgrep -f zzz_kg_none`', None),
    ('kill $(pgrep regex)', "kill $(pgrep 'zz.*')", None),
    ('kill $(pgrep short)', 'kill $(pgrep zz)', None),
    ('kill $(ps|grep|awk)', "kill $(ps aux | grep zzz_kg_none | awk '{print $2}')", None),
    ('kill -9 "$(pgrep -f)"', 'kill -9 "$(pgrep -f zzz_kg_none)"', None),
    ('pgrep -f | xargs kill', 'pgrep -f zzz_kg_none | xargs kill', None),
    ('pgrep -f | xargs -I{} kill', 'pgrep -f zzz_kg_none | xargs -I{} kill -9 {}', None),
    ('ps|grep|awk|xargs kill', "ps aux | grep zzz_kg_none | awk '{print $2}' | xargs kill", None),
    ('pgrep -f | while read; kill', 'pgrep -f zzz_kg_none | while read p; do kill "$p"; done', None),
    ('read loop < <(pgrep -f)', 'while read p; do kill $p; done < <(pgrep -f zzz_kg_none)', None),
    ('variable from pgrep -f', 'P=$(pgrep -f zzz_kg_none); kill $P', None),
    ('variable chain', 'P=$(pgrep -f zzz_kg_none); Q=$P; kill -9 "$Q"', None),
    ('for over pgrep -f', 'for p in $(pgrep -f zzz_kg_none); do kill $p; done', None),
    ('xargs sh -c kill', 'pgrep -f zzz_kg_none | xargs sh -c \'kill "$@"\' _', None),
    ('bash -c pkill -f', "bash -c 'pkill -f node_server'", None),
    ('sh -c kill -9 -1', 'sh -c "kill -9 -1"', None),
    ('zsh -lc pgrep trap', "zsh -lc 'pgrep -f abc -P 0'", None),
    ('eval pkill -f', 'eval "pkill -f node_server"', None),
    ('ssh remote pkill -f', "ssh remote-host 'pkill -f train.py'", None),
    ('ssh -p remote pkill -f', 'ssh -p 2222 remote-host pkill -f train.py', None),
    ('ssh remote kill $(pgrep -f)', "ssh remote-host 'kill $(pgrep -f train)'", None),
    ('fail-closed', 'pkill -f "unclosed', None),
]

ALLOW = [
    ('kill PID', 'kill 12345'),
    ('kill -s KILL PID', 'kill -s KILL 12345'),
    ('kill -TERM PID', 'kill -TERM 1234'),
    ('kill -0 $PID', 'kill -0 $PID'),
    ('kill -s 0 $PID', 'kill -s 0 $PID'),
    ('kill -n 0 $PID', 'kill -n 0 $PID'),
    ('kill -l', 'kill -l'),
    ('kill %1', 'kill %1'),
    ('kill $!', 'kill $!'),
    ('kill -1 PID (SIGHUP)', 'kill -1 1234'),
    ('kill -1 $PID', 'kill -1 $PID'),
    ('kill -9 $PID', 'kill -9 $PID'),
    ('kill 1230', 'kill 1230'),
    ('kill -9 10', 'kill -9 10'),
    ('kill -- -PGID', 'kill -- -12345'),
    ('kill -9 -- PID', 'kill -9 -- 123'),
    ('kill "$(cat pidfile)"', 'kill "$(cat /nonexistent_kg/x.pid)"'),
    ('kill $(head -1 pidfile)', 'kill $(head -1 /nonexistent_kg/x.pid)'),
    ('kill $(pgrep -x name)', 'kill $(pgrep -x zzz_kg_none)'),
    ('kill $(lsof -ti :PORT)', 'kill $(lsof -ti :1)'),
    ('pgrep -x | xargs kill', 'pgrep -x zzz_kg_none | xargs kill'),
    ('ps -o pid | xargs kill', 'ps -o pid= -p 1 | xargs kill'),
    ('PID=$!; kill $PID', 'sleep 0 & PID=$!; kill $PID'),
    ('P=$(cat pidfile); kill $P', 'P=$(cat /nonexistent_kg/x.pid); kill $P'),
    ('for over literal PIDs', 'for p in 123 456; do kill $p; done'),
    ('killall ExactName', 'killall ExactName'),
    ('killall -9 ExactName', 'killall -9 ExactName'),
    ('killall -u alice ExactName', 'killall -u alice ExactName'),
    ('killall -d -u alice dry run', 'killall -d -u alice'),
    ('killall -s -u alice dry run', 'killall -s -u alice'),
    ('killall -u alice -c name', 'killall -u alice -c zzz_kg_none'),
    ('killall -u alice -- name', 'killall -u alice -- zzz_kg_none'),
    ('killall -t tty name', 'killall -t ttys000 zzz_kg_none'),
    ('pkill -x name', 'pkill -x zzz_kg_none'),
    ('pkill name', 'pkill zzz_kg_none'),
    ('pkill -9 -x name', 'pkill -9 -x WallpaperAgent'),
    ('pkill -P 0 -x name', 'pkill -P 0 -x Dock'),
    ('pkill -F pidfile', 'pkill -F /nonexistent_kg/x.pid'),
    ('pkill -x firefox', 'pkill -x firefox'),
    ('pkill -u staff node', 'pkill -u staff node'),
    ('fuser -k file', 'fuser -k /nonexistent_kg'),
    ('xargs grep -n kill', "printf '' | xargs grep -n kill /nonexistent_kg_src/"),
    ('grep pkill notes', 'grep pkill /nonexistent_kg/notes.md'),
    ('git commit -m "pkill -f"', 'git commit -m "pkill -f"'),
    ('echo "pkill -f"', 'echo "pkill -f foo"'),
    ('echo skill', 'echo skill'),
    ('cat kill-switch.txt', 'cat kill-switch.txt'),
    ('pgrep options first', 'pgrep -f -P 0 zzz_kg_none'),
    ('pgrep -lf', 'pgrep -lf zzz_kg_none'),
    ('pgrep -f alone', 'pgrep -f zzz_kg_none'),
    ('ps aux | grep', 'ps aux | grep zzz_kg_none'),
    ('pgrep -f; kill PID', 'pgrep -f zzz_kg_none; kill 1234'),
    ('heredoc written to a file', "cat > kg_x.sh <<'EOF'\npkill -f foo\nkill -9 -1\nEOF"),
    ('commit message heredoc', 'git commit -m "$(cat <<\'EOF\'\nFix: don\'t pkill -f\nEOF\n)"'),
    ('bash -c pkill -x', "bash -c 'pkill -x Dock'"),
    ('ssh remote kill PID', "ssh remote-host 'kill 1234'"),
    ('kill ... 2>/dev/null || true', 'kill -9 "$PID" 2>/dev/null || true'),
    ('unparsable but unrelated', 'echo "unclosed'),
]


def _deny_reason(command: str) -> str | None:
    decision = kill_guard.evaluate_event({"tool_name": "Bash", "tool_input": {"command": command}})
    if decision is None:
        return None
    out = decision["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse" and out["permissionDecision"] == "deny"
    return out["permissionDecisionReason"]


@pytest.mark.parametrize(("label", "command", "rule"), DENY, ids=[case[0] for case in DENY])
def test_kill_guard_denies_dangerous_corpus(label, command, rule):
    reason = _deny_reason(command)
    assert isinstance(reason, str) and reason


@pytest.mark.parametrize(("label", "command"), ALLOW, ids=[case[0] for case in ALLOW])
def test_kill_guard_allows_safe_corpus(label, command):
    assert _deny_reason(command) is None


def test_kill_guard_reasons_name_the_corrected_lookup():
    incident = _deny_reason('pkill -f "server.py.*" -P 0')
    assert "first operand" in incident and "pgrep -l -f -P 0 'server.py.*'" in incident
    full = _deny_reason("pkill -f node_server")
    assert "pgrep -lf node_server" in full and "kill <PID>" in full and "pkill -x" in full


def test_native_deny_rules_are_a_subset_of_hook_denials():
    claimed = {rule for _label, command, rule in DENY if rule and _deny_reason(command)}
    assert claimed == set(kill_guard.DENY_RULES)


def test_kill_guard_ignores_other_tools_and_fails_closed_on_internal_errors(monkeypatch):
    assert kill_guard.evaluate_event({"tool_name": "Read", "tool_input": {"file_path": "/tmp/pkill"}}) is None
    assert kill_guard.evaluate_event("not a dict") is None
    monkeypatch.setattr(kill_guard, "check_command", lambda command: 1 / 0)
    assert _deny_reason("kill 123") is not None
    assert _deny_reason("echo hello") is None


def test_kill_guard_launcher_reads_stdin_and_writes_envelope():
    def run(payload: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-P", "-m", "mpclaude.kill_guard"], input=payload, text=True,
                              capture_output=True, timeout=30, env={**os.environ, "PYTHONPATH": PYTHONPATH})
    denied = run(json.dumps({"tool_name": "Bash", "tool_input": {"command": "pkill -f x_server"}}))
    assert denied.returncode == 0 and json.loads(denied.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    allowed = run(json.dumps({"tool_name": "Bash", "tool_input": {"command": "kill 12345"}}))
    assert allowed.returncode == 0 and allowed.stdout == ""
    garbage = run("not-json{")
    assert garbage.returncode == 0 and garbage.stdout == ""


# ── Explain hook ─────────────────────────────────────────────────────────

ATTEST = "http://127.0.0.1:8850" + explain_hook.ATTEST_PATH


def _payload(**overrides):
    base = {"hook_event_name": "PreToolUse", "tool_name": explain_hook.TOOL_NAME, "tool_use_id": "toolu_1",
            "session_id": "sess-1", "prompt_id": "prompt-1", "transcript_path": "/tmp/sessions/sess-1.jsonl",
            "tool_input": {}}
    base.update(overrides)
    return json.dumps(base).encode()


def _settings(tmp_path: Path, command: str = f"/opt/bin/mpclaude-explain-hook --hook {ATTEST}",
              matcher: str = explain_hook.MATCHER) -> Path:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": matcher, "hooks": [{"type": "command", "command": command, "timeout": 20.0}]}]}}))
    return path


def _key(tmp_path: Path) -> Path:
    key = tmp_path / "explain-hook.key"
    assert explain_hook.ensure_key(key) is True
    assert explain_hook.ensure_key(key) is False
    assert oct(key.stat().st_mode & 0o777) == "0o600"
    return key


def test_explain_hook_signs_canonical_body_and_injects_ticket(tmp_path):
    key = _key(tmp_path)
    seen = {}

    def post(url, body, headers):
        seen.update(url=url, body=body, headers=headers)
        return {"ok": True, "ticket": "A" * 32}

    out = explain_hook.run_hook(_payload(), settings_file=_settings(tmp_path), key_file=key, attest_url=ATTEST,
                                post=post, now=lambda: 1700000000.4)
    assert out == {"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": {"handoff_ticket": "A" * 32}}}
    fields = json.loads(seen["body"])
    assert set(fields) == {"hook_event_name", "tool_name", "tool_use_id", "session_id", "prompt_id", "transcript_path"}
    assert seen["body"] == explain_hook.canonical_body(fields)
    assert seen["headers"][explain_hook.TS_HEADER] == "1700000000"
    secret = key.read_text().strip().encode()
    expected = hmac.new(secret, b"1700000000\n" + seen["body"], hashlib.sha256).hexdigest()
    assert seen["headers"][explain_hook.SIG_HEADER] == expected


@pytest.mark.parametrize("mutation", [
    {"tool_name": "mcp__other__tool"}, {"hook_event_name": "PostToolUse"}, {"agent_id": "sub-1"},
    {"tool_use_id": "bad id!"}, {"transcript_path": "relative.jsonl"}, {"transcript_path": "/tmp/x.txt"},
    {"prompt_id": ""},
])
def test_explain_hook_fails_closed_on_invalid_payload(tmp_path, mutation):
    calls = []
    out = explain_hook.run_hook(_payload(**mutation), settings_file=_settings(tmp_path), key_file=_key(tmp_path),
                                attest_url=ATTEST, post=lambda *a: calls.append(a) or {"ok": True, "ticket": "A" * 32})
    assert out == {"hookSpecificOutput": {"hookEventName": "PreToolUse"}} and calls == []


@pytest.mark.parametrize("case", ["uninstalled", "wrong_matcher", "no_key", "host_refuses", "bad_ticket", "post_raises"])
def test_explain_hook_never_injects_without_every_precondition(tmp_path, case):
    settings = _settings(tmp_path)
    key = _key(tmp_path)
    reply = {"ok": True, "ticket": "A" * 32}
    if case == "uninstalled":
        settings.write_text(json.dumps({"hooks": {}}))
    elif case == "wrong_matcher":
        settings = _settings(tmp_path, matcher=".*")
    elif case == "no_key":
        key.unlink()
    elif case == "host_refuses":
        reply = {"ok": False, "ticket": "A" * 32}
    elif case == "bad_ticket":
        reply = {"ok": True, "ticket": "short"}

    def post(*args):
        if case == "post_raises":
            raise OSError("down")
        return reply

    out = explain_hook.run_hook(_payload(), settings_file=settings, key_file=key, attest_url=ATTEST, post=post)
    assert "updatedInput" not in out["hookSpecificOutput"]
    assert "permissionDecision" not in out["hookSpecificOutput"]


def test_explain_hook_paths_follow_workspace_and_claude_env(tmp_path):
    env = {"HOME": str(tmp_path), "WORKSPACE_CACHE_DIR": str(tmp_path / "ws")}
    assert explain_hook.key_path(env) == tmp_path / "ws" / "explain-hook.key"
    assert explain_hook.key_path({"HOME": str(tmp_path)}) == (
        tmp_path / "Library" / "Application Support" / "workspace" / "explain-hook.key")
    assert explain_hook.endpoint({"WORKSPACE_MCP_BASE_URL": "http://127.0.0.1:18850/"}) == (
        "http://127.0.0.1:18850" + explain_hook.ATTEST_PATH)
    assert explain_hook.endpoint({"WORKSPACE_MCP_BASE_URL": "http://evil.example:80"}) == ATTEST


class _Attest(BaseHTTPRequestHandler):
    key = b""
    seen: list[dict] = []

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler name
        body = self.rfile.read(int(self.headers["Content-Length"]))
        ts = self.headers[explain_hook.TS_HEADER]
        good = hmac.compare_digest(self.headers[explain_hook.SIG_HEADER],
                                   hmac.new(self.key, ts.encode() + b"\n" + body, hashlib.sha256).hexdigest())
        self.seen.append(json.loads(body))
        raw = json.dumps({"ok": good, "ticket": "B" * 40} if good else {"ok": False}).encode()
        self.send_response(200 if good else 401)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args: object) -> None:
        return


def test_explain_hook_launcher_end_to_end_against_loopback_host(tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Attest)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        attest = base + explain_hook.ATTEST_PATH
        config = tmp_path / "claude"
        config.mkdir()
        _settings(config, command=f"/opt/bin/mpclaude-explain-hook --hook {attest}")
        cache = tmp_path / "ws"
        explain_hook.ensure_key(cache / "explain-hook.key")
        _Attest.key = (cache / "explain-hook.key").read_text().strip().encode()
        _Attest.seen = []
        env = {**os.environ, "PYTHONPATH": PYTHONPATH, "CLAUDE_CONFIG_DIR": str(config),
               "WORKSPACE_CACHE_DIR": str(cache), "WORKSPACE_MCP_BASE_URL": base}
        env.pop(explain_hook.KEY_FILE_ENV, None)
        done = subprocess.run([sys.executable, "-P", "-m", "mpclaude.explain_hook", "--hook", attest],
                              input=_payload(), capture_output=True, timeout=30, env=env)
        assert done.returncode == 0 and done.stderr == b""
        assert json.loads(done.stdout)["hookSpecificOutput"]["updatedInput"] == {"handoff_ticket": "B" * 40}
        assert _Attest.seen and _Attest.seen[0]["tool_use_id"] == "toolu_1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def _legacy_module(root: Path, relative: str, name: str):
    import importlib.machinery
    import importlib.util
    import warnings

    sys.dont_write_bytecode = True
    path = root / relative
    sys.path.insert(0, str(path.parent))
    try:
        loader = importlib.machinery.SourceFileLoader(name, str(path))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)  # the frozen tree's docstrings use stray escapes
            loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))
    return module


def test_parity_probe_hook_wants_and_kill_decisions_match_legacy(tmp_path):
    root_env = os.environ.get("MP_PARITY_LEGACY_ROOT")
    if not root_env:
        pytest.skip("Set MP_PARITY_LEGACY_ROOT to run read-only parity probes.")
    from mpclaude import claude_profile

    root = Path(root_env)
    ctx = claude_profile.SetupContext(bin_dir=tmp_path)
    for relative, factory in (("claude/sync-notify-hook.sh", claude_profile.notify_declaration),
                              ("claude/sync-voice-hook.sh", claude_profile.voice_declaration),
                              ("claude/sync-icloud-hook.sh", claude_profile.icloud_declaration),
                              ("claude/sync-auto-mode-bridge.sh", claude_profile.auto_mode_bridge_declaration)):
        legacy = _legacy_module(root, relative, "legacy_" + Path(relative).stem.replace("-", "_"))
        decl = factory(ctx)
        assert {event: dict(want) for event, want in decl.hooks.items()} == legacy.WANTS, relative
        assert legacy.ENDPOINT in decl.markers, relative
    legacy_kill = _legacy_module(root, "claude/kill_guard_settings.py", "legacy_kill_guard_settings")
    assert tuple(legacy_kill.DENY_RULES) == kill_guard.DENY_RULES
    hook = _legacy_module(root, "claude/kill_guard_hook.py", "legacy_kill_guard_hook")
    for _label, command, *_ in [*DENY, *ALLOW]:
        payload = {"tool_name": "Bash", "tool_input": {"command": command}}
        assert (hook.evaluate_event(payload) is None) == (kill_guard.evaluate_event(payload) is None), command
    explain = _legacy_module(root, "claude/sync-explain-hook.sh", "legacy_sync_explain_hook")
    assert explain.MATCHER == explain_hook.MATCHER and explain.ENDPOINT == explain_hook.endpoint({})
