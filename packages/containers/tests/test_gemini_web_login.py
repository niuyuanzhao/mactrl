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
from mpcontainers import browser_login, cli
from mpcontainers.browser_login import run_browser_login
from mpcontainers.cli import main
from mpcontainers.gemini_web_login import run_login
from mpcontainers.prune import LOGIN_PROJECT_PREFIX, compose_projects

from test_lifecycle import is_compose, make_manager, result

HELPER = "gemini-web-login"
WEB = "gemini-web2api"
ACCOUNT = "existing-account"
EMAIL = "test@example.invalid"
COOKIE = "fixture-private-cookie"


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
        self.browser_task_state = "done"
        self.after_stop = lambda: None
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
                self.storage_content = json.dumps({"cookies": [{"name": "fixture", "value": COOKIE}],
                                                   "origins": [{"origin": "https://example.invalid", "localStorage": [
                                                       {"name": "fixture", "value": "日本語"},
                                                   ]}], "aistudio2api": {"source": {"browser": "camoufox",
                                                                                   "email": self.storage_email}}},
                                                  ensure_ascii=False, indent=2) + "\r\n"
                self.storage.write_bytes(self.storage_content.encode("utf-8"))
                self.storage.chmod(0o600)
        elif is_compose(argv, "stop", HELPER):
            assert self.running
            self.running = False
            self.after_stop()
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
            tasks = [] if not self.completed else [{"kind": "login", "view": "fixture",
                                                   "state": self.browser_task_state,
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

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self.http))

    def run(self, action="login", *, timeout=5):
        out = io.StringIO()
        code = run_login(self.manager, action, timeout, out, http_client=self.client)
        return code, self.events(out, private=(self.storage_email, EMAIL))

    def capture(self, action="capture", *, output=None, timeout=5):
        out = io.StringIO()
        code = run_browser_login(self.manager, action, timeout, out, output=output, http_client=self.client)
        return code, self.events(out)

    def events(self, out, *, private=()):
        text = out.getvalue()
        for secret in (*private, COOKIE, "fixture-password", "unredacted-", "ADMIN_PASSWORD"):
            assert secret not in text
        return [json.loads(line) for line in text.splitlines()]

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
    monkeypatch.setattr(browser_login, '_SWEEP_WAIT_S', .3)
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


@pytest.fixture
def browser_cli(harness, tmp_path, monkeypatch):
    cfg = tmp_path / 'browser-stacks.yaml'
    cfg.write_text(yaml.safe_dump({'stacks': {'aistudio2api': {'enabled': True}}, 'data_root': str(harness.root)}))

    def capture(*args, **kwargs):
        return run_browser_login(*args, **kwargs, http_client=harness.client)

    monkeypatch.setattr(cli, 'run_browser_login', capture)

    def invoke(*args):
        out, err = io.StringIO(), io.StringIO()
        code = main(['--config', str(cfg), 'browser-login', *args], ports=harness.manager.ports, out=out, err=err)
        for secret in (COOKIE, 'fixture-password', 'unredacted-'):
            assert secret not in err.getvalue()
        return code, harness.events(out), err.getvalue()

    return invoke


@pytest.mark.parametrize('existing', [False, True])
def test_browser_capture_dispatch_exports_exact_state_after_stop(harness, browser_cli, tmp_path, monkeypatch, existing):
    monkeypatch.setenv('HOME', str(tmp_path))
    output = tmp_path / 'private' / 'exports' / 'state.json'
    previous = output.with_name('old-hard-link.json')
    if existing:
        output.parent.mkdir(parents=True)
        output.write_text('previous')
        output.chmod(0o644)
        os.link(output, previous)
    publish = browser_login.stage_and_publish_pinned

    def export(fd, name, data, **kwargs):
        assert harness.deployed and not harness.running and harness.storage.is_file()
        assert data == harness.storage.read_bytes()
        assert output.exists() == existing
        return publish(fd, name, data, **kwargs)

    monkeypatch.setattr(browser_login, 'stage_and_publish_pinned', export)
    code, events, err = browser_cli('capture', '--out', '~/private/exports/state.json', '--timeout-s', '5')
    assert code == 0 and not err
    assert [row['phase'] for row in events[:-1]] == ['starting', 'helper_ready', 'waiting_login', 'exporting', 'cleanup']
    assert [row['url_hint'] for row in events[1:3]] == ['gwlogin', 'gwlogin']
    assert events[-1] == {'event': 'result', 'ok': True, 'email': EMAIL, 'cookie_count': 1,
                          'output': str(output.resolve()), 'state': 'captured'}
    assert all(EMAIL not in str(row) for row in events[:-1])
    assert output.read_bytes() == harness.storage_content.encode('utf-8')
    assert output.stat().st_mode & 0o777 == 0o600
    if existing:
        assert previous.read_text() == 'previous' and not output.samefile(previous)
    else:
        assert all(parent.stat().st_mode & 0o777 == 0o700 for parent in (output.parent, output.parent.parent))
    assert harness.requests and {port for port, *_ in harness.requests} == {12048}
    harness.assert_removed()


@pytest.mark.parametrize('kind', ['symlink', 'dangling', 'directory', 'fifo', 'parent', 'helper-data', 'locks', 'empty', 'dot'])
def test_browser_capture_rejects_unsafe_output_before_docker(harness, browser_cli, tmp_path, kind):
    output = tmp_path / 'state.json'
    if kind in {'symlink', 'dangling'}:
        referent = tmp_path / 'referent'
        if kind == 'symlink':
            referent.write_text('unchanged')
        output.symlink_to(referent)
    elif kind == 'directory':
        output.mkdir()
    elif kind == 'fifo':
        os.mkfifo(output)
    elif kind == 'parent':
        referent = tmp_path / 'referent'
        referent.mkdir()
        output.symlink_to(referent, target_is_directory=True)
        output = output / 'not-created' / 'state.json'
    elif kind == 'helper-data':
        output = harness.data.with_name(HELPER.upper()) / 'state.json'
    elif kind == 'locks':
        output = harness.lease
    elif kind == 'empty':
        output = ''
    elif kind == 'dot':
        output = f'{tmp_path}/not-created/.'
    code, events, err = browser_cli('capture', '--output', str(output))
    assert code == 2 and not err and events[-1]['error'] == 'invalid_output'
    assert harness.docker.calls == [] and harness.requests == []
    assert not harness.data.exists() and not harness.lease.parent.exists()
    if kind == 'parent':
        assert not list(referent.iterdir())
    if kind == 'symlink':
        assert referent.read_text() == 'unchanged'


@pytest.mark.parametrize('timeout', ['0', '-1', 'nan', 'inf', 'no-number'])
def test_browser_capture_rejects_invalid_timeout_before_docker(harness, browser_cli, tmp_path, timeout):
    output = tmp_path / 'not-created' / 'state.json'
    code, events, err = browser_cli('capture', '--out', str(output), '--timeout-s', timeout)
    assert code == 2 and not events and '--timeout-s' in err
    assert harness.docker.calls == [] and harness.requests == [] and not output.parent.exists()


@pytest.mark.parametrize('owner', ['gemini-web', 'browser-login'])
def test_browser_status_and_cancel_share_the_gemini_lease(harness, browser_cli, tmp_path, owner):
    output = tmp_path / 'state.json'
    idle = {'ok': True, 'state': 'idle', 'cli_active': False, 'running': False, 'data_present': False}
    assert browser_cli('status') == (0, [idle], '')
    assert not harness.lease.parent.exists()

    # Exercise actual lock ownership by both flows, in both directions.
    def while_owner_active():
        active = {**idle, 'state': 'running', 'cli_active': True, 'data_present': True}
        if owner == 'gemini-web':
            assert browser_cli('status') == (0, [active], '')
            for args in (('capture', '--out', str(output)), ('cancel',)):
                code, events, err = browser_cli(*args)
                assert code == 3 and not err and events[-1]['error'] == 'already_running'
        else:
            assert harness.run('status') == (0, [active])
            for action in ('login', 'cancel'):
                code, events = harness.run(action)
                assert code == 3 and events[-1]['error'] == 'already_running'
        assert not output.exists()

    harness.after_stop = while_owner_active
    assert (harness.run() if owner == 'gemini-web' else harness.capture(output=output))[0] == 0
    harness.after_stop = lambda: None

    harness.deployed = harness.running = True
    harness.data.mkdir()
    assert browser_cli('status') == (0, [{**idle, 'state': 'leftover', 'running': True, 'data_present': True}], '')
    previous_requests = list(harness.requests)
    code, events, err = browser_cli('cancel')
    assert code == 0 and not err and events[-1] == {'event': 'result', 'ok': True, 'state': 'idle'}
    assert harness.requests == previous_requests
    harness.assert_removed()
    assert browser_cli('status') == (0, [idle], '')


def test_browser_capture_tears_down_on_write_failure(harness, tmp_path, monkeypatch):
    output = tmp_path / 'state.json'

    def fail(*_args, **_kwargs):
        assert harness.deployed and not harness.running
        raise OSError('unredacted-export-output')

    monkeypatch.setattr(browser_login, 'stage_and_publish_pinned', fail)
    code, events = harness.capture(output=output)
    assert code == 1 and events[-1]['error'] == 'export_failed' and events[-2]['phase'] == 'cleanup'
    assert not output.exists()
    harness.assert_removed()


@pytest.mark.parametrize('swap', ['target', 'parent'])
def test_browser_capture_refuses_symlink_swapped_in_during_capture(harness, tmp_path, swap):
    parent = tmp_path / 'output'
    output = parent / 'state.json'
    referent = tmp_path / 'other'
    referent.mkdir()
    original = referent / output.name
    original.write_text('unchanged')
    retired = tmp_path / 'retired'

    def replace():
        if swap == 'parent':
            parent.rename(retired)
            parent.symlink_to(referent, target_is_directory=True)
        else:
            output.symlink_to(original)

    harness.after_stop = replace
    code, events = harness.capture(output=output)
    assert code == 1 and events[-1]['error'] == 'export_failed'
    assert original.read_text() == 'unchanged' and not (retired / output.name).exists()
    harness.assert_removed()


def test_browser_capture_waits_for_final_state_even_when_snapshot_exists(harness, tmp_path):
    harness.browser_task_state = 'running'
    output = tmp_path / 'state.json'
    code, events = harness.capture(output=output, timeout=.15)
    assert code == 124 and events[-1]['error'] == 'timeout'
    assert harness.storage_content and not output.exists()
    assert not any(row.get('phase') == 'exporting' for row in events)
    harness.assert_removed()


def test_browser_capture_cancel_signal_stops_before_publication(harness, tmp_path):
    output = tmp_path / 'state.json'
    harness.after_stop = lambda: signal.raise_signal(signal.SIGTERM)
    code, events = harness.capture(output=output)
    assert code == 130 and events[-1]['error'] == 'cancelled'
    assert not output.exists()
    assert not any(row.get('phase') == 'exporting' for row in events)
    harness.assert_removed()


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
