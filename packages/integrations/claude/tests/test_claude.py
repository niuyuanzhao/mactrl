import hashlib
import json
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

import mpclaude.supervisor as supervisor_module
from mpclaude import (
    ClaudeSelectBackend, McpRegistryReconciler, NewSession, OpenShell,
    PanelSpec, SessionSupervisor, tmux_context_is_live,
)
from mpcore.fs import file_lock, write_file_locked
from mpcore.process import ProcessResult
from mpcore.tmux import TmuxClient, TmuxTarget


def _result(argv, output=b"", code=0):
    return ProcessResult(argv=list(argv), returncode=code, stdout=output, stderr=b"", timed_out=False, duration_ms=0)


def test_mcp_read_only_plan_and_apply_preserve_unmanaged(tmp_path):
    path = tmp_path / ".claude.json"
    current = {"mine": {"command": "old"}, "theirs": {"command": "user"}}
    path.write_text(json.dumps({"mcpServers": current}))
    calls = []

    def runner(argv):
        calls.append(argv)
        assert argv[:2] == ["claude", "mcp"] and argv[-2:] == ["--scope", "user"]
        if argv[2] == "remove":
            del current[argv[3]]
        elif argv[2] == "add-json":
            assert argv[3] not in current
            current[argv[3]] = json.loads(argv[4])
        else:
            pytest.fail("Unexpected Claude command")
        path.write_text(json.dumps({"mcpServers": current}))
        return _result(argv)

    mcp = McpRegistryReconciler(tmp_path, {"mine": {"command": "new"}, "extra": {"command": "new"}},
                               managed_names=("mine",), runner=runner)
    assert [action.op for action in mcp.plan().actions] == ["update", "add"]
    assert mcp.plan().pruned_skipped == ["theirs"]
    assert mcp.apply(dry_run=True).dry_run
    assert not calls and list(tmp_path.iterdir()) == [path]
    assert mcp.apply().verified
    assert [argv[2] for argv in calls] == ["remove", "add-json", "add-json"]
    assert current["theirs"] == {"command": "user"}
    assert not mcp.plan().has_changes

    collision = McpRegistryReconciler(tmp_path, {"theirs": {"command": "changed"}}, runner=runner)
    assert collision.plan().actions[0].reason == "existing resource is unmanaged"
    assert not collision.apply().verified
    assert len(calls) == 3


def test_mcp_plan_payload_is_detached_and_unmanaged_match_is_not_verified(tmp_path):
    desired = {"server": {"command": "example", "args": ["--plain"], "env": {"MODE": "example"}}}
    registry = tmp_path / ".claude.json"
    runner = lambda argv: pytest.fail("Unexpected MCP command")
    mcp = McpRegistryReconciler(tmp_path, desired, runner=runner)
    payload = mcp.plan().actions[0].payload
    payload["args"].clear()
    payload["env"]["MODE"] = "mutated"
    assert mcp.plan().actions[0].payload == desired["server"]
    registry.write_text(json.dumps({"mcpServers": desired}))
    assert not mcp.apply(dry_run=True).verified
    assert not mcp.apply().verified
    managed = McpRegistryReconciler(tmp_path, desired, managed_names=("server",), runner=runner)
    assert managed.apply(dry_run=True).verified
    assert managed.apply().verified


@pytest.mark.parametrize("unsafe", [
    {"headers": {"Authorization": "Bearer unsafe-fixture"}}, {"headers": {"x-api-key": "unsafe-fixture"}},
    {"headers": {"Authorization": "Bearer ${TOKEN:-unsafe-fixture}"}}, {"env": {"DB_PASSWORD": "unsafe-fixture"}},
    {"env": {"SERVICE_SECRET": "unsafe-fixture"}}, {"args": ["--token", "unsafe-fixture"]},
    {"args": ["--password=unsafe-fixture"]}, {"args": ["--header=Authorization: unsafe-fixture"]},
    {"args": ["--header Authorization: unsafe-fixture"]}, {"args": ["--key", "unsafe-fixture"]},
    {"args": ["Authorization:", "Bearer unsafe-fixture"]}, {"args": ["--header", "x-api-key: unsafe-fixture"]},
    {"args": ["https://example.test/?api_key=unsafe-fixture"]}, {"url": "https://user:unsafe-fixture@example.test"},
])
@pytest.mark.parametrize("location", ["desired", "rollback"])
def test_mcp_preflights_entire_batch_without_exposing_credentials(tmp_path, unsafe, location):
    path = tmp_path / ".claude.json"
    safe = {"command": "server", "env": {"SERVICE_TOKEN": "${SERVICE_TOKEN}"}}
    old = {"command": "old"} | (unsafe if location == "rollback" else {})
    new = safe | (unsafe if location == "desired" else {})
    before = json.dumps({"mcpServers": {"owned": old}}).encode()
    path.write_bytes(before)
    mcp = McpRegistryReconciler(tmp_path, {"early": safe, "owned": new}, managed_names=("owned",),
                               runner=lambda argv: pytest.fail("Preflight must not launch any command"))
    report = mcp.apply()
    assert not report.verified and not report.applied and report.errors
    assert "unsafe-fixture" not in str(report)
    assert path.read_bytes() == before


def test_mcp_passes_unresolved_credential_references(tmp_path):
    path = tmp_path / ".claude.json"
    spec = {"command": "example", "headers": {"Authorization": "Bearer ${MCP_TOKEN}"},
            "env": {"API_KEY": "${API_KEY}"}, "args": ["--token", "${MCP_TOKEN}", "--password=${DB_PASSWORD}"]}

    def runner(argv):
        assert json.loads(argv[4]) == spec
        path.write_text(json.dumps({"mcpServers": {"server": spec}}))
        return _result(argv)

    assert McpRegistryReconciler(tmp_path, {"server": spec}, runner=runner).apply().verified


@pytest.mark.parametrize("failure", ["add", "removed_but_failed", "still_present"])
def test_mcp_write_failure_restores_previous_managed_registration(tmp_path, failure):
    path = tmp_path / ".claude.json"
    previous = {"command": "existing", "args": []}
    registry = {"owned": previous, "foreign": {"command": "user"}}
    path.write_text(json.dumps({"mcpServers": registry}))

    calls = []

    def runner(argv):
        assert argv[3] == "owned"
        calls.append(argv[2])
        if argv[2] == "remove":
            if failure != "still_present":
                del registry["owned"]
            path.write_text(json.dumps({"mcpServers": registry}))
            return _result(argv, code=int(failure != "add"))
        spec = json.loads(argv[4])
        if spec != previous:
            return _result(argv, code=1)
        registry["owned"] = spec
        path.write_text(json.dumps({"mcpServers": registry}))
        return _result(argv)

    mcp = McpRegistryReconciler(tmp_path, {"owned": {"command": "new"}}, managed_names=("owned",), runner=runner)
    report = mcp.apply()
    assert not report.verified and report.errors
    assert len(calls) == {"add": 3, "removed_but_failed": 2, "still_present": 1}[failure]
    assert json.loads(path.read_bytes())["mcpServers"] == {"owned": previous, "foreign": {"command": "user"}}


def test_picker_shared_selection_and_typed_commands(tmp_path):
    calls = []
    rows = ["Zulu", "Alpha", "Beta"]
    panels = [PanelSpec(name, lambda: rows, str, str) for name in ("running", "tools", "recent", "saved")]
    picker = ClaudeSelectBackend(panels, start_session=lambda command: calls.append(("new", command)),
                                 launch_shell=lambda command: calls.append(("shell", command)))
    for panel in panels:
        assert picker.render(panel.id).selected.id == "Zulu"
        assert picker.move(panel.id, 1).selected.id == "Alpha"
        assert picker.render(panel.id, "et").selected.id == "Beta"
        assert picker.render(panel.id, "").selected.id == "Alpha"
    rows.reverse()
    assert picker.render("running").selected.id == "Alpha"
    new, shell = NewSession(tmp_path, "Example"), OpenShell(tmp_path)
    picker.new_session(new)
    picker.open_shell(shell)
    with pytest.raises(TypeError):
        picker.new_session(shell)
    assert calls == [("new", new), ("shell", shell)]


@pytest.mark.parametrize("socket_ok,pane_ok,pid_ok,tty_ok,code", [
    (True, True, True, True, 0), (True, True, True, False, 0), (False, True, True, True, 0),
    (True, False, True, True, 0), (True, True, False, True, 0), (True, True, True, True, 1),
])
def test_tmux_context_requires_socket_pane_pid_and_tty(socket_ok, pane_ok, pid_ok, tty_ok, code):
    good_socket, good_pane, good_tty = "/tmp/example/socket", "%7", "/dev/ttys007"
    env = {"TMUX": f"{good_socket},31,0", "TMUX_PANE": good_pane, "TERM": "example"}

    calls = []

    def runner(argv):
        calls.append(argv)
        assert argv[1:3] == ["-L", "isolated"] and argv[-3:-1] == [good_pane, "--"]
        assert "#{pid}\t#{pane_tty}" in argv[-1]
        fields = (good_socket if socket_ok else "/tmp/example/other", good_pane if pane_ok else "%8",
                  "31" if pid_ok else "32", good_tty if tty_ok else "/dev/ttys008")
        return _result(argv, ("\t".join(fields) + "\n").encode(), code)

    client = TmuxClient(TmuxTarget(socket="isolated", pane=good_pane), runner=runner)
    expected = socket_ok and pane_ok and pid_ok and tty_ok and code == 0
    assert tmux_context_is_live(env, good_tty, tmux_client=client) is expected
    assert ("TMUX" in env, "TMUX_PANE" in env) == (expected, expected)
    assert len(calls) == 1


@pytest.mark.parametrize("pid", ["", "0", "00", "-1", "+31", " 31", "٣١"])
def test_invalid_tmux_pid_is_stripped_without_query(pid):
    env = {"TMUX": f"/tmp/example/socket,{pid},0", "TMUX_PANE": "%7", "TERM": "example"}
    client = TmuxClient(TmuxTarget(socket="isolated", pane="%7"), runner=lambda argv: pytest.fail("Unexpected query"))
    assert not tmux_context_is_live(env, "/dev/ttys007", tmux_client=client)
    assert env == {"TERM": "example"}


def test_supervisor_shared_pins_exclude_deletion(tmp_path):
    binary = tmp_path / "release"
    binary.write_bytes(b"release fixture")
    first = SessionSupervisor({})
    second = SessionSupervisor({})
    pinned, release = Barrier(2), Barrier(2)

    def reader():
        with second.pin(binary):
            pinned.wait(timeout=3)
            release.wait(timeout=3)

    with ThreadPoolExecutor(1) as pool, first.pin(binary):
        future = pool.submit(reader)
        pinned.wait(timeout=3)
        try:
            with pytest.raises(BlockingIOError):
                second.delete(binary)
            assert binary.exists()
        finally:
            release.wait(timeout=3)
            future.result(timeout=3)
    first.delete(binary)
    assert not binary.exists()


@pytest.mark.parametrize("replace", [False, True])
def test_delete_waits_for_canonical_publish_lock_and_rejects_new_inode(tmp_path, monkeypatch, replace):
    binary = tmp_path / "release"
    binary.write_bytes(b"previous")
    lock = binary.with_name(".release.lock")
    waiting = Barrier(2)

    def observed_lock(path):
        assert path == lock
        waiting.wait(timeout=3)
        return file_lock(path)

    monkeypatch.setattr(supervisor_module, "file_lock", observed_lock)
    with ThreadPoolExecutor(1) as pool:
        with file_lock(lock):
            future = pool.submit(SessionSupervisor({}).delete, binary)
            waiting.wait(timeout=3)
            assert binary.read_bytes() == b"previous"
            if replace:
                write_file_locked(binary, b"replacement", already_locked=True)
        if replace:
            with pytest.raises(RuntimeError, match="changed"):
                future.result(timeout=3)
            assert binary.read_bytes() == b"replacement"
        else:
            future.result(timeout=3)
            assert not binary.exists()


def test_version_attestation_precedes_execution_and_check_is_exact(tmp_path):
    binary = tmp_path / "release"
    data = b"known release fixture"
    binary.write_bytes(data)
    calls = []

    def runner(argv):
        staged = Path(argv[0])
        calls.append(staged)
        assert staged != binary and argv[1:] == ["--version"]
        assert staged.read_bytes() == data
        assert stat.S_IMODE(staged.stat().st_mode) == stat.S_IMODE(staged.parent.stat().st_mode) == 0o700
        return _result(argv, b"2.1.3 (Claude Code)\n")

    digest = hashlib.sha256(data).hexdigest()
    supervisor = SessionSupervisor({"2.1.3": digest}, runner=runner)
    assert supervisor.check_version(binary) == "2.1.3"
    with pytest.raises(PermissionError):
        SessionSupervisor({"2.1.4": digest}, runner=runner).check_version(binary)
    binary.write_bytes(b"unattested fixture")
    with pytest.raises(PermissionError):
        supervisor.check_version(binary)
    assert len(calls) == 2 and all(not staged.parent.exists() for staged in calls)


def test_version_executes_staged_bytes_with_native_runner(tmp_path):
    binary = tmp_path / "release"
    data = b"#!/bin/sh\nprintf '%s\\n' '2.1.3 fixture'\n"
    binary.write_bytes(data)
    binary.chmod(0o600)
    assert SessionSupervisor({"2.1.3": hashlib.sha256(data).hexdigest()}).check_version(binary) == "2.1.3"


def test_version_rejects_bytes_changed_between_hash_and_copy(tmp_path, monkeypatch):
    binary = tmp_path / "release"
    data = b"attested fixture"
    binary.write_bytes(data)
    copy = supervisor_module.shutil.copyfileobj

    def changed_copy(source, destination):
        binary.write_bytes(b"changed fixture")
        copy(source, destination)

    monkeypatch.setattr(supervisor_module.shutil, "copyfileobj", changed_copy)
    runner = lambda argv: pytest.fail("Changed staged bytes must not execute")
    with pytest.raises(PermissionError, match="Staged release"):
        SessionSupervisor({"2.1.3": hashlib.sha256(data).hexdigest()}, runner=runner).check_version(binary)


def test_attestation_rejects_replaced_path_during_probe(tmp_path):
    binary, replacement = tmp_path / "release", tmp_path / "replacement"
    binary.write_bytes(b"attested fixture")
    replacement.write_bytes(b"different fixture")
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()

    def runner(argv):
        replacement.replace(binary)
        assert Path(argv[0]).read_bytes() == b"attested fixture"
        return _result(argv, b"2.1.3 (Claude Code)\n")

    with pytest.raises(PermissionError, match="changed during"):
        SessionSupervisor({"2.1.3": digest}, runner=runner).check_version(binary)


def test_mcp_rejects_unknown_opaque_fields_before_argv(tmp_path):
    called = []
    reconciler = McpRegistryReconciler(
        tmp_path,
        {"srv": {"type": "http", "url": "https://mcp.example.test", "opaqueSecret": "plain-value"}},
        managed_names=("srv",),
        runner=lambda argv: (called.append(argv), _result(argv))[1],
    )
    report = reconciler.apply()
    assert report.verified is False
    assert any("Unsupported MCP declaration fields" in err for err in report.errors)
    assert called == []

