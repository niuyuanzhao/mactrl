"""Desktop banner leg of the bell: target decision table, exact argv, suppression, and route wiring.

Every test injects a fake runner: no real notification is posted and no real tmux client is queried.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import sys
from typing import Any
from urllib.parse import urlencode

import pytest
from tornado.httpclient import AsyncHTTPClient
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpcore.process import ProcessResult
from mpnotifications.bundle import NotificationsBundle
from mpnotifications.desktop import DesktopNotifier, classify_client, parse_ps_table, pick_notify_target
from mpnotifications.webpush import generate_vapid_key_file
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig

SELF_PID = 4242
OSA = ["osascript", "-e", "on run argv", "-e", "display notification (item 1 of argv) with title (item 2 of argv)",
       "-e", "end run", "--"]
PS = """  PID  PPID COMM
  1     0 /sbin/launchd
  870   1 /System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal
  930 870 login
  940 930 -zsh
  950 940 tmux
 4242   1 /opt/homebrew/opt/python@3.14/bin/python3.14
 5000 4242 tmux
 6000   1 /usr/sbin/sshd
 6001 6000 sshd-session: user@ttys003
 6002 6001 -zsh
 6003 6002 tmux
 7000   1 /Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge
 7001 7000 tmux
 8001 8002 tmux
 8002 8001 tmux
"""


def _result(argv: list[str], rc: int = 0, out: str = "", err: str = "") -> ProcessResult:
    return ProcessResult(argv=argv, returncode=rc, stdout=out.encode(), stderr=err.encode(), timed_out=False, duration_ms=1.0)


class FakeRunner:
    """Answers tmux list-clients and ps from fixtures and records every argv; never executes anything."""

    def __init__(self, *, clients: str = "950\n", tmux_rc: int = 0, ps: str = PS, notifier_rc: int = 0) -> None:
        self.clients, self.tmux_rc, self.ps, self.notifier_rc = clients, tmux_rc, ps, notifier_rc
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], *, timeout: float) -> ProcessResult:
        assert timeout <= 8.0
        self.calls.append(list(argv))
        if "list-clients" in argv:
            return _result(argv, self.tmux_rc, self.clients if self.tmux_rc == 0 else "", "no server running")
        if argv[0].rsplit("/", 1)[-1] == "ps":
            return _result(argv, 0, self.ps)
        return _result(argv, self.notifier_rc, "", "execution error" if self.notifier_rc else "")

    def banners(self) -> list[list[str]]:
        return [c for c in self.calls if c[0].rsplit("/", 1)[-1] == "osascript"]


def _notifier(runner: FakeRunner, presence=None, **kwargs: Any) -> DesktopNotifier:
    return DesktopNotifier(tmux_socket="mp-test-banner", runner=runner, terminal_presence=presence, self_pid=lambda: SELF_PID,
                           **kwargs)


def test_ps_table_and_ancestry_classification() -> None:
    table = parse_ps_table(PS)
    assert table[7000] == (1, "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")
    assert classify_client(950, table, SELF_PID)[0] == "tty"
    assert classify_client(5000, table, SELF_PID) == ("web", f"server pid {SELF_PID} in ancestry")
    assert classify_client(6003, table, SELF_PID) == ("ssh", "sshd-session: user@ttys003")
    assert classify_client(7001, table, SELF_PID)[0] == "unknown"
    assert classify_client(8001, table, SELF_PID)[1].startswith("cycle at pid")
    assert classify_client(99, table, SELF_PID) == ("unknown", "pid 99 not in table after 0 hops")
    chain = {i: (i + 1, "node") for i in range(1, 40)}
    assert classify_client(1, chain, SELF_PID) == ("unknown", "exceeded 24 hops")


def test_target_table_matches_legacy() -> None:
    assert pick_notify_target("tty", None, 0) == ("mac", "local terminal")
    assert pick_notify_target("web", "local", 1) == ("mac", "web on loopback entrance")
    assert pick_notify_target("web", "serve", 1) == (None, "serve entrance (phone already pushed)")
    assert pick_notify_target("web", "local", 0) == (None, "0 live ws clients")
    assert pick_notify_target("web", "local", 2) == (None, "2 live ws clients")
    assert pick_notify_target("web", None, 1) == (None, "unknown entrance None")
    assert pick_notify_target("ssh", None, 1)[0] is None
    assert pick_notify_target("unknown", None, 1)[0] is None


def test_local_terminal_posts_banner_with_exact_argv_and_text_as_data() -> None:
    runner = FakeRunner(clients="950\n")
    title, body = 'alpha · Waiting for approval', 'he said "hi" \\ and $(rm -rf /)'
    outcome = _notifier(runner).dispatch(title, body)
    assert outcome == {"target": "mac", "reason": "local terminal [tty: login]", "delivered": True}
    assert runner.calls == [
        ["tmux", "-L", "mp-test-banner", "list-clients", "-t", "code", "-F", "#{client_pid}"],
        ["ps", "-axo", "pid=,ppid=,comm="],
        [*OSA, body, title],
    ]


def test_web_terminal_needs_one_loopback_socket_and_configured_commands_are_used() -> None:
    runner = FakeRunner(clients="5000\n")
    custom = _notifier(runner, presence=lambda: ["local"], notifier_command=["/usr/bin/osascript"], tmux_session="work",
                       tmux_bin="/opt/homebrew/bin/tmux", ps_command=["/bin/ps", "-axo", "pid=,ppid=,comm="])
    assert custom.dispatch("t", "b")["target"] == "mac"
    assert runner.calls[0][:5] == ["/opt/homebrew/bin/tmux", "-L", "mp-test-banner", "list-clients", "-t"]
    assert runner.calls[0][5] == "work" and runner.calls[1][0] == "/bin/ps"
    assert runner.calls[2] == ["/usr/bin/osascript", *OSA[1:], "b", "t"]


@pytest.mark.parametrize(
    ("runner", "presence", "reason"),
    [
        (FakeRunner(clients="5000\n"), lambda: ["serve"], "serve entrance (phone already pushed)"),
        (FakeRunner(clients="5000\n"), lambda: [], "0 live ws clients"),
        (FakeRunner(clients="5000\n"), lambda: ["local", "local"], "2 live ws clients"),
        (FakeRunner(clients="5000\n"), None, "terminal presence is not wired"),
        (FakeRunner(clients="6003\n"), None, "ssh client"),
        (FakeRunner(clients="7001\n"), None, "unclassified client"),
        (FakeRunner(clients="950\n5000\n"), None, "2 tmux clients"),
        (FakeRunner(tmux_rc=1), None, "no tmux client"),
        (FakeRunner(clients="950\n", ps=""), None, "ps snapshot failed"),
    ],
)
def test_uncertain_or_remote_clients_suppress_the_banner(runner: FakeRunner, presence, reason: str) -> None:
    outcome = _notifier(runner, presence=presence).dispatch("t", "b")
    assert outcome["target"] is None and outcome["delivered"] is False and reason in outcome["reason"]
    assert runner.banners() == []


def test_disabled_leg_runs_nothing_and_notifier_failure_is_reported() -> None:
    idle = FakeRunner()
    assert _notifier(idle, enabled=False).dispatch("t", "b") == {"target": None, "reason": "disabled", "delivered": False}
    assert idle.calls == []
    failing = FakeRunner(notifier_rc=1)
    assert _notifier(failing).dispatch("t", "b") == {"target": "mac", "reason": "local terminal [tty: login]", "delivered": False}
    with pytest.raises(ValueError):
        DesktopNotifier(notifier_command=[])


@asynccontextmanager
async def _serve(config: WorkspaceConfig, bundle: NotificationsBundle):
    app = create_workspace_app(config, bundles=(bundle,))
    server = HTTPServer(app)
    sockets = bind_sockets(0, "127.0.0.1")
    server.add_sockets(sockets)
    http = AsyncHTTPClient(force_instance=True)
    try:
        yield http, f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
    finally:
        http.close()
        server.stop()
        await server.close_all_connections()
        close_workspace_app(app)


@pytest.mark.skipif(sys.platform != "darwin", reason="the desktop leg is enabled on macOS only")
def test_bell_route_posts_banner_after_push_and_debounce_suppresses_it(tmp_path: Path) -> None:
    pem = tmp_path / "vapid.pem"
    generate_vapid_key_file(pem)
    (tmp_path / "docs").mkdir()
    config = WorkspaceConfig(
        docs_root=tmp_path / "docs", state_dir=tmp_path / "state", cache_dir=tmp_path / "cache",
        tmux_socket="mp-test-banner-route", sessions_root=tmp_path / "sessions",
        bundle_settings={"notifications": {
            "vapid_key": {"name": "vapid", "source": "plain_file", "location": str(pem)},
            "subject": "mailto:ops@example.com", "summary": {"enabled": False},
            "desktop": {"notifier_command": ["osascript"], "tmux_session": "code"},
        }},
    )
    pushed: list[dict[str, Any]] = []
    runner = FakeRunner(clients="950\n")

    def sender(_sub: Any, body: bytes, _secret: Any, _ips: Any) -> int:
        pushed.append(json.loads(body))
        return 201

    bundle = NotificationsBundle.from_workspace_config(config, sender=sender, resolver=lambda _h: ("93.184.216.34",),
                                                      desktop_runner=runner)
    bundle.router.subscribe("phone", "https://push.example.test/p", scope="workspace-bell", p256dh="BKeyX", auth="AuthX")
    form = urlencode({"w": "win", "p": "/work/alpha", "s": ""}).encode()

    async def run() -> None:
        async with _serve(config, bundle) as (http, base):
            async def bell() -> dict[str, Any]:
                resp = await http.fetch(base + "/api/push/bell", method="POST", body=form,
                                        headers={"Content-Type": "application/x-www-form-urlencoded"}, raise_error=False)
                assert resp.code == 200
                return json.loads(resp.body)

            first = await bell()
            assert set(first) == {
                "ok", "sent", "failed", "all_ok", "partial", "total", "live_sent",
                "status", "notification_id", "targets",
            } and first["sent"] == 1 and first["all_ok"] is True and first["failed"] == 0
            for _ in range(200):
                if runner.banners():
                    break
                await asyncio.sleep(0.01)
            assert runner.banners() == [[*OSA, pushed[0]["body"], pushed[0]["title"]]]
            assert runner.calls[0] == ["tmux", "-L", "mp-test-banner-route", "list-clients", "-t", "code", "-F", "#{client_pid}"]
            # Negative control: a debounced bell neither pushes nor posts a banner.
            assert (await bell())["skipped"] == "debounced"
            await asyncio.sleep(0.1)
            assert len(runner.banners()) == 1 and len(pushed) == 1

    asyncio.run(run())


@pytest.mark.skipif(sys.platform != "darwin", reason="the desktop leg is enabled on macOS only")
def test_local_live_sse_subscriber_suppresses_duplicate_osascript_banner_and_restores_on_close(tmp_path: Path) -> None:
    from mpcore.watch import SseParser

    pem = tmp_path / "vapid.pem"
    generate_vapid_key_file(pem)
    (tmp_path / "docs").mkdir()
    config = WorkspaceConfig(
        docs_root=tmp_path / "docs", state_dir=tmp_path / "state", cache_dir=tmp_path / "cache",
        tmux_socket="mp-test-banner-dedup", sessions_root=tmp_path / "sessions",
        bundle_settings={"notifications": {
            "vapid_key": {"name": "vapid", "source": "plain_file", "location": str(pem)},
            "subject": "mailto:ops@example.com", "summary": {"enabled": False},
            "desktop": {"notifier_command": ["osascript"], "tmux_session": "code"},
        }},
    )
    runner = FakeRunner(clients="950\n")
    bundle = NotificationsBundle.from_workspace_config(config, sender=lambda *_: 201, resolver=lambda _h: ("93.184.216.34",),
                                                      desktop_runner=runner)

    async def run() -> None:
        async with _serve(config, bundle) as (http, base):
            parser = SseParser()
            got_sync = asyncio.Event()
            got_msg = asyncio.Event()

            def on_chunk(chunk: bytes) -> None:
                for ev in parser.feed(chunk):
                    if ev.event == "watch_sync":
                        got_sync.set()
                    elif ev.event == "message":
                        got_msg.set()

            stream_task = http.fetch(
                base + "/api/push/events",
                headers={"Sec-Fetch-Site": "same-origin"},
                streaming_callback=on_chunk,
                request_timeout=10.0,
                raise_error=False,
            )
            await asyncio.wait_for(got_sync.wait(), timeout=3.0)
            assert bundle.live_subscriber_count("local") == 1

            # While a local live SSE client is listening, osascript is suppressed to avoid double banners.
            r1 = await http.fetch(base + "/api/push/bell?p=/work/first", method="POST", body=b"", raise_error=False)
            assert r1.code == 200
            await asyncio.wait_for(got_msg.wait(), timeout=3.0)
            await asyncio.sleep(0.08)
            assert runner.banners() == []

            # Once the local SSE client disconnects, osascript resumes for subsequent bells.
            bundle.close()
            await asyncio.wait_for(stream_task, timeout=3.0)
            assert bundle.live_subscriber_count("local") == 0

            r2 = await http.fetch(base + "/api/push/bell?p=/work/second", method="POST", body=b"", raise_error=False)
            assert r2.code == 200
            for _ in range(200):
                if runner.banners():
                    break
                await asyncio.sleep(0.01)
            assert len(runner.banners()) == 1

    asyncio.run(run())
