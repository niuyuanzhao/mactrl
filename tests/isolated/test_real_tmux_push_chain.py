"""Exercise real tmux BEL output through curl, workspace SSE, and a stub push service."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest
from tornado.httpclient import AsyncHTTPClient
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.watch import SseParser
from mpnotifications.bundle import NotificationsBundle
from mpnotifications.router import NotificationRouter
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.background import verify_tmux_bell_hooks
from mpworkspace.config import WorkspaceConfig

_TMUX_CONFIG = (Path(__file__).resolve().parents[2]
                / "packages/integrations/claude/src/mpclaude/assets/tmux.conf")


def test_real_tmux_active_and_background_bells_reach_both_channels(tmp_path, monkeypatch):
    tmux_bin = shutil.which("tmux")
    curl_bin = shutil.which("curl")
    if not tmux_bin or not curl_bin:
        pytest.skip("tmux and curl are required for the real bell chain")

    async def check(socket_dir: str) -> None:
        # Short socket path and the config's explicit no-watcher suffix. Always start
        # with an empty config and pin the ephemeral URL before sourcing the real one.
        socket_name = f"{uuid4().hex[:8]}_mpcfgcheck"
        project = tmp_path / "same project"
        project.mkdir()
        env = {
            "PATH": os.pathsep.join((str(Path(tmux_bin).parent), str(Path(curl_bin).parent), "/usr/bin", "/bin")),
            "HOME": str(tmp_path), "TERM": "xterm-256color", "TMUX_TMPDIR": socket_dir, "TMPDIR": socket_dir,
        }
        monkeypatch.setenv("TMUX_TMPDIR", socket_dir)
        monkeypatch.delenv("TMUX", raising=False)
        command = [tmux_bin, "-L", socket_name]

        def tmux(*args: str, expect_success: bool = True) -> str:
            result = subprocess.run([*command, *args], env=env, capture_output=True, text=True, timeout=5)
            if expect_success:
                assert result.returncode == 0, result.stderr
            return result.stdout.strip()

        scope = "workspace-bell"
        pushed: list[dict] = []
        live: list[dict] = []
        sync = asyncio.Event()
        received = asyncio.Event()

        def send(_sub, data, _private_key, _ips):
            pushed.append(json.loads(data))
            return 201

        router = NotificationRouter(
            tmp_path / "state/push-subscriptions.json", CredentialBroker(env={"TEST_VAPID": "stub-key"}),
            sender=send, resolver=lambda _: ("93.184.216.34",),
            vapid_ref=SecretRef(name="vapid", source="env", location="TEST_VAPID"), target_cooldown_s=0,
        )
        router.subscribe("test-device", "https://push.example.invalid/device/stub", scope=scope,
                         p256dh="stub-p256dh", auth="stub-auth")
        bundle = NotificationsBundle(router, sessions_root=tmp_path / "sessions")
        config = WorkspaceConfig(docs_root=project, state_dir=tmp_path / "state", cache_dir=tmp_path / "cache",
                                 tmux_socket=socket_name)
        app = create_workspace_app(config, bundles=(bundle,))
        server = HTTPServer(app)
        sockets = bind_sockets(0, "127.0.0.1")
        port = sockets[0].getsockname()[1]
        assert port != 8850
        server.add_sockets(sockets)
        base = f"http://127.0.0.1:{port}"
        http = AsyncHTTPClient(force_instance=True)
        parser = SseParser()

        def on_chunk(chunk: bytes) -> None:
            for frame in parser.feed(chunk):
                if frame.event == "watch_sync":
                    sync.set()
                else:
                    live.append(json.loads(frame.data))
                    if len(live) >= 2:
                        received.set()

        stream = http.fetch(base + "/api/push/events", headers={"Sec-Fetch-Site": "same-origin"},
                            streaming_callback=on_chunk, request_timeout=12)
        try:
            await asyncio.wait_for(sync.wait(), 3)
            tmux("-f", "/dev/null", "new-session", "-d", "-s", "code", "-n", "active", "-c", str(project), "/bin/sh")
            tmux("set-option", "-g", "@mp_bell_url", base + "/api/push/bell")
            tmux("source-file", str(_TMUX_CONFIG))
            assert verify_tmux_bell_hooks(socket_name, tmux_bin=tmux_bin) == (True, [])
            tmux("new-window", "-d", "-t", "code:", "-n", "background", "-c", str(project), "/bin/sh")
            expected = {}
            for window in ("active", "background"):
                sid = str(uuid4())
                target = f"code:{window}"
                tmux("set-option", "-w", "-t", target, "@sid", sid)
                tmux("set-option", "-w", "-t", target, "@proj", str(project))
                expected[sid] = tmux("display-message", "-pt", target, "#{window_id} #{pane_id}").split()
            assert tmux("display-message", "-pt", "code:", "#{window_name}") == "active"
            for window in ("active", "background"):
                tmux("send-keys", "-t", f"code:{window}", "-l", r"printf '\a'")
                tmux("send-keys", "-t", f"code:{window}", "Enter")
            await asyncio.wait_for(received.wait(), 6)
            async with asyncio.timeout(6):
                while len(pushed) < 2 or bundle._push_tasks:
                    await asyncio.sleep(0.01)
            assert len(live) == len(pushed) == 2
            assert {event["sid"] for event in live} == {event["sid"] for event in pushed} == expected.keys()
            assert len({event["tag"] for event in live}) == 2
            assert len({event["id"] for event in live}) == 2
            by_sid = {event["sid"]: event for event in pushed}
            for event in live:
                web = by_sid[event["sid"]]
                assert event["source"] == web["source"] == "bell"
                assert event["proj"] == web["proj"] == str(project)
                assert event["id"] == web["id"] == web["notification_id"]
                assert len(event["id"]) == 32
                # Older copies of the hook support session IDs but not window/pane IDs.
                if "wid" in event:
                    assert [event["wid"], event["pid"]] == [web["wid"], web["pid"]] == expected[event["sid"]]
        finally:
            tmux("kill-server", expect_success=False)
            bundle.close()
            try:
                await asyncio.wait_for(stream, 3)
            finally:
                http.close()
                server.stop()
                await server.close_all_connections()
                close_workspace_app(app)

    with TemporaryDirectory(prefix="mpbells-", dir="/tmp") as socket_dir:
        asyncio.run(check(socket_dir))
