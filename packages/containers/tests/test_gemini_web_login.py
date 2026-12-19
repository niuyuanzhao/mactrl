from __future__ import annotations

import fcntl
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import httpx
import pytest
import yaml

from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.fs import file_lock
from mpcontainers import gemini_web_login
from mpcontainers.cli import main
from mpcontainers.gemini_web_login import run_login
from mpcontainers.prune import LOGIN_PROJECT_PREFIX, compose_projects

from test_lifecycle import is_compose, make_manager, result

HELPER = "gemini-web-login"
WEB = "gemini-web2api"
ACCOUNT = "existing-account"
EMAIL = "test@example.invalid"


class LoginHarness:
    def __init__(self, tmp_path: Path) -> None:
        self.manager, self.docker = make_manager(tmp_path, self.compose, {"aistudio2api": {"enabled": True}})
        self.root = self.manager.resolved.data_root
        self.data = self.root / HELPER
        self.lease = self.root / ".locks" / f"{HELPER}.lock"
        self.fence = self.root / ".locks" / f"{HELPER}.compose.lock"
        self.storage = self.data / "auth" / "not-an-email" / "storage-state.json"
        self.web_env = self.root / WEB / ".env"
        self.web_env.parent.mkdir(parents=True)
        self.web_env.write_text("ADMIN_USERNAME=fixture-admin\nADMIN_PASSWORD=fixture-password\n")
        self.web_env.chmod(0o600)
        self.account = {"account_id": ACCOUNT, "email": EMAIL, "enabled": True, "state": "auth_required"}
        self.storage_email = "Test@Example.INVALID"
        self.storage_content = ""
        self.deployed = False
        self.running = False
        self.completed = True
        self.signal_on_tasks = None
        self.signal_during_cleanup = False
        self.reachable = True
        self.verified_state = "ready"
        self.import_state = "initializing"
        self.down_error = False
        self.unscoped = False
        self.mutations = []
        self.requests = []

    def compose(self, argv):
        if is_compose(argv, "config", "json"):
            service = argv[-1]
            return json.dumps({"services": {service: {
                "volumes": [{"type": "bind", "source": str(self.root / service), "target": "/data"}],
                "ports": [{"host_ip": "127.0.0.1" if not self.unscoped else "0.0.0.0", "protocol": "tcp",
                           "published": "12048" if service == HELPER else "8007"}],
            }}}).encode()
        if any(is_compose(argv, word, HELPER) for word in ("up", "stop", "down")):
            self.check_fence(argv)
        if is_compose(argv, "up", HELPER):
            assert "--no-deps" in argv and "--no-build" in argv
            assert any(a.startswith(f"--project-name={LOGIN_PROJECT_PREFIX}") for a in argv)
            assert (self.data / ".env").stat().st_mode & 0o777 == 0o600
            self.deployed = self.running = True
            if self.completed:
                self.storage.parent.mkdir(parents=True)
                self.storage_content = json.dumps({"cookies": [{"name": "fixture"}], "origins": [],
                                                   "aistudio2api": {"source": {"browser": "camoufox",
                                                                              "email": self.storage_email}}})
                self.storage.write_text(self.storage_content)
                self.storage.chmod(0o600)
        elif is_compose(argv, "stop", HELPER):
            assert self.running
            self.running = False
        elif is_compose(argv, "down", HELPER):
            if self.signal_during_cleanup:
                signal.raise_signal(signal.SIGTERM)
            if self.down_error:
                return result(argv, code=1, stderr=b"unredacted-docker-output")
            self.deployed = self.running = False
        elif argv[3] == "ps":
            assert any(a.startswith(f"label=com.docker.compose.project={LOGIN_PROJECT_PREFIX}") for a in argv)
            present = self.deployed if "--all" in argv else self.running
            return b"abc123abc123\n" if present else b""
        else:
            raise AssertionError(f"Unscoped command: {argv}")
        return None

    def check_fence(self, argv):
        # The mutating child must receive exactly the held fence, so it keeps the fence if the CLI dies.
        inherited = self.docker.calls[-1][1].get("pass_fds")
        assert inherited is not None and len(inherited) == 1, argv
        assert os.path.samestat(os.fstat(inherited[0]), self.fence.stat())
        probe = os.open(self.fence, os.O_RDONLY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe)

    def http(self, request: httpx.Request) -> httpx.Response:
        port, path = request.url.port, request.url.path
        self.requests.append((port, path, request.method))
        if port == 8007 and not self.reachable:
            raise httpx.ConnectError("unredacted-network-output", request=request)
        if path == "/health":
            assert port == 12048 and self.running
            return httpx.Response(200, json={"status": "ok"})
        if path == "/api/auth/login":
            assert request.method == "POST"
            body = json.loads(request.content)
            if port == 12048:
                ref = SecretRef(name="fixture", source="dotenv_key", location=str(self.data / ".env"),
                                key="ADMIN_PASSWORD", require_mode_0600=True)
                assert body == {"username": "admin", "password": CredentialBroker().resolve(ref).reveal()}
                cookie = "aistudio_admin"
            else:
                assert body == {"username": "fixture-admin", "password": "fixture-password"}
                cookie = "gw_admin"
            return httpx.Response(200, json={"authenticated": True}, headers={"set-cookie": f"{cookie}=token; Path=/"})
        if port == 12048:
            assert request.headers["cookie"] == "aistudio_admin=token"
            assert path == "/api/accounts/tasks"
            if self.signal_on_tasks:
                signal.raise_signal(self.signal_on_tasks)
            tasks = [] if not self.completed else [{"kind": "login", "view": "fixture", "state": "done",
                                                   "items": [{"state": "done", "label": self.storage_email}]}]
            return httpx.Response(200, json={"tasks": tasks})
        assert request.headers["cookie"] == "gw_admin=token"
        if path == "/api/accounts":
            assert request.method == "GET"
            return httpx.Response(200, json={"accounts": [self.account]})
        assert request.method == "POST" and not self.running
        self.mutations.append(path)
        if path == f"/api/accounts/{ACCOUNT}/cookie":
            assert json.loads(request.content) == {"cookies": self.storage_content}
            state = self.import_state
        elif path == f"/api/accounts/{ACCOUNT}/verify":
            state = self.verified_state
        else:
            raise AssertionError(f"Unexpected mutation: {path}")
        return httpx.Response(200, json={"account": {**self.account, "state": state}})

    def run(self, action="login", *, timeout=5):
        out = io.StringIO()
        code = run_login(self.manager, action, timeout, out,
                         http_client=lambda: httpx.Client(transport=httpx.MockTransport(self.http)))
        text = out.getvalue()
        for private in (self.storage_email, EMAIL, "fixture-password", "unredacted-"):
            assert private not in text
        return code, [json.loads(line) for line in text.splitlines()]

    def assert_removed(self):
        assert not self.deployed
        assert not self.data.exists()
        assert self.web_env.is_file()
        assert self.docker.matching(lambda a: is_compose(a, "down", HELPER))


@pytest.fixture
def harness(tmp_path):
    with (fixture := LoginHarness(tmp_path)).manager:
        yield fixture


def test_login_imports_only_matched_identity_after_browser_stops(harness):
    code, events = harness.run()
    assert code == 0
    assert [row['phase'] for row in events[:-1]] == [
        'starting', 'helper_ready', 'waiting_login', 'importing', 'verifying', 'cleanup',
    ]
    assert events[2]['url_hint'] == 'gwlogin'
    assert events[-1] == {'event': 'result', 'ok': True, 'account': ACCOUNT, 'state': 'ready'}
    assert harness.mutations == [f'/api/accounts/{ACCOUNT}/cookie', f'/api/accounts/{ACCOUNT}/verify']
    assert harness.requests.count((8007, '/api/accounts', 'GET')) == 2
    harness.assert_removed()


def test_email_mismatch_refuses_import_and_tears_down(harness):
    harness.storage_email = 'wrong@example.invalid'
    code, events = harness.run()
    assert code != 0 and events[-1]['error'] == 'email_mismatch'
    assert harness.mutations == []
    harness.assert_removed()


def test_ready_import_skips_verify(harness):
    harness.import_state = 'ready'
    code, events = harness.run()
    assert code == 0 and events[-1]['state'] == 'ready'
    assert harness.mutations == [f'/api/accounts/{ACCOUNT}/cookie']
    harness.assert_removed()


def test_verify_does_not_report_unready_account_as_success(harness):
    harness.verified_state = 'auth_required'
    code, events = harness.run()
    assert code != 0 and events[-1]['error'] == 'verify_failed'
    harness.assert_removed()


def test_timeout_cleans_up(harness):
    harness.completed = False
    code, events = harness.run(timeout=.15)
    assert code == 124 and events[-1]['error'] == 'timeout'
    assert any(event.get('phase') == 'waiting_login' for event in events)
    assert harness.mutations == []
    harness.assert_removed()


@pytest.mark.parametrize('signum', [signal.SIGINT, signal.SIGTERM])
def test_interrupt_cleans_up_even_if_signalled_again(harness, signum):
    harness.completed = False
    harness.signal_on_tasks = signum
    harness.signal_during_cleanup = True
    code, events = harness.run()
    assert code == 130 and events[-1]['error'] == 'cancelled'
    assert harness.mutations == []
    harness.assert_removed()


def test_cancel_is_idempotent_and_never_contacts_web(harness):
    harness.data.mkdir()
    harness.deployed = True
    for _ in range(2):
        code, events = harness.run('cancel')
        assert code == 0 and events[-1] == {'event': 'result', 'ok': True, 'state': 'idle'}
    assert harness.requests == []
    harness.assert_removed()
    assert len(harness.docker.matching(lambda a: is_compose(a, 'down', HELPER))) == 2


def test_active_lease_blocks_duplicate_login_and_cancel(harness):
    with file_lock(harness.lease):
        for action in ('login', 'cancel'):
            code, events = harness.run(action)
            assert code == 3 and events[-1]['error'] == 'already_running'
        code, events = harness.run('status')
        assert events == [{'ok': True, 'state': 'running', 'cli_active': True, 'running': False,
                           'data_present': False}]
    assert not harness.docker.matching(lambda a: is_compose(a, HELPER))
    assert harness.requests == []


def test_orphaned_running_helper_is_leftover_not_running(harness):
    # Without a live CLI holding the lease, a running container belongs to a killed CLI.
    harness.deployed = harness.running = True
    harness.data.mkdir()
    code, events = harness.run()
    assert code == 3 and events[-1]['error'] == 'leftover_helper'
    assert harness.running and harness.data.is_dir()
    assert not harness.docker.matching(lambda a: is_compose(a, HELPER))
    assert harness.run('status')[1][0]['state'] == 'leftover'
    assert harness.run('cancel')[0] == 0
    harness.assert_removed()


def test_orphaned_compose_child_fences_sweep_until_it_exits(harness, monkeypatch):
    monkeypatch.setattr(gemini_web_login, '_SWEEP_WAIT_S', .3)
    harness.data.mkdir()
    harness.deployed = True
    with file_lock(harness.fence) as fd:
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], pass_fds=(fd,),
                                 start_new_session=True)
    try:
        # The CLI that spawned the child is gone; only the child still holds the fence.
        code, events = harness.run('cancel')
        assert code == 1 and events[-1]['error'] == 'cleanup_failed'
        code, events = harness.run()
        assert code == 3 and events[-1]['error'] == 'leftover_helper'
        assert harness.run('status')[1][0] == {'ok': True, 'state': 'leftover', 'cli_active': False,
                                               'running': False, 'data_present': True}
        assert not harness.docker.matching(lambda a: is_compose(a, 'down', HELPER))
        assert harness.data.is_dir() and harness.deployed
    finally:
        child.terminate()
        child.wait(5)
    assert harness.run('cancel')[0] == 0
    harness.assert_removed()


def test_web2api_unreachable_does_not_start_helper(harness):
    harness.reachable = False
    code, events = harness.run()
    assert code != 0 and events[-1]['error'] == 'web2api_unreachable'
    assert not harness.data.exists()
    assert not harness.docker.matching(lambda a: is_compose(a, 'up', HELPER))


def test_cleanup_failure_is_reported_and_can_be_swept(harness):
    harness.down_error = True
    code, events = harness.run()
    assert code != 0 and events[-1]['error'] == 'cleanup_failed'
    assert harness.deployed and not harness.running
    assert harness.data.is_dir()
    harness.down_error = False
    assert harness.run('cancel')[0] == 0
    harness.assert_removed()


def test_non_loopback_configuration_never_sends_credentials(harness):
    harness.unscoped = True
    code, events = harness.run()
    assert code != 0 and events[-1]['error'] == 'config_error'
    assert harness.requests == []


def test_status_and_help_via_standalone_cli(harness, tmp_path):
    cfg = tmp_path / 'stacks.yaml'
    cfg.write_text(yaml.safe_dump({'stacks': {'aistudio2api': {'enabled': True}}, 'data_root': str(harness.root)}))
    out = io.StringIO()
    code = main(['--config', str(cfg), 'gemini-web', 'login', '--status'], ports=harness.manager.ports, out=out)
    assert code == 0
    assert json.loads(out.getvalue()) == {'ok': True, 'cli_active': False, 'running': False, 'data_present': False,
                                          'state': 'idle'}
    assert not (harness.root / '.locks').exists()
    calls = len(harness.docker.calls)
    out = io.StringIO()
    assert main(['gemini-web', 'login', '--help'], ports=harness.manager.ports, out=out) == 0
    assert '--cancel' in out.getvalue() and '--timeout-s' in out.getvalue()
    for invalid in (['--timeout-s', 'nan'], ['--timeout-s', '0'], ['--status', '--cancel'], ['--cancel', '--timeout-s', '2']):
        assert main(['--config', str(cfg), 'gemini-web', 'login', *invalid], ports=harness.manager.ports) == 2
    assert len(harness.docker.calls) == calls


def test_transient_project_is_excluded_from_legacy_project_inventory():
    def docker(argv, _timeout):
        return result(argv, f'mactrl-legacy\n{LOGIN_PROJECT_PREFIX}fixture\n'.encode())

    assert compose_projects(docker, 'default') == {'mactrl-legacy'}


def test_failure_event_uses_the_catalog_message_and_omits_the_event_key_for_status():
    from mpcontainers.gemini_web_login import _ERRORS, failure_event

    status = failure_event('config_error', 'status')
    assert status == {'ok': False, 'error': 'config_error', 'message': _ERRORS['config_error']}
    login = failure_event('config_error', 'login')
    assert login['event'] == 'result' and login['message'] == _ERRORS['config_error']
