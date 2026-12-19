"""I5 service alert delivery is independent of Claude session notifications."""

from __future__ import annotations

import asyncio
import threading

import pytest

from mpnotifications.bundle import NotificationsBundle
from test_wave7_notifications_live import _make_router


@pytest.mark.parametrize("local_viewer", [False, True])
def test_service_alert_delivers_all_scopes_live_and_desktop(tmp_path, local_viewer):
    sent, desktop_calls, listener_calls = [], [], []
    router = _make_router(tmp_path, sent, clock=lambda: 1000.0)
    targets = {"https://push.example.test/one", "https://push.example.test/two"}
    for index, endpoint in enumerate(sorted(targets)):
        router.subscribe(f"client-{index}", endpoint, scope=f"scope-{index}", p256dh="fake-key", auth="fake-auth")
    finished = threading.Event()

    class Desktop:
        enabled = True

        def dispatch(self, title, body):
            desktop_calls.append((title, body))
            finished.set()

    class NeverCompose:
        def compose(self, *_args):
            pytest.fail("A service alert must not access the Claude-session composer.")

    async def check():
        bundle = NotificationsBundle(router, composer=NeverCompose(), desktop=Desktop())
        bundle.add_ring_listener(listener_calls.append)
        live = bundle._watch_hub.subscribe()
        token = bundle._register_live_sub("local" if local_viewer else "serve", live)
        try:
            bundle.service_alert(key="gateway:unreachable", title="Service warning", body="Gateway down", severity="critical")
            await asyncio.wait_for(asyncio.gather(*bundle._service_tasks), 5.0)
            if local_viewer:
                assert not finished.is_set()
            else:
                assert await asyncio.to_thread(finished.wait, 2.0)
                assert desktop_calls == [("Service warning", "Gateway down")]
            assert {endpoint for endpoint, _ in sent} == targets
            expected = {"source": "service", "title": "Service warning", "body": "Gateway down",
                        "key": "gateway:unreachable", "severity": "critical", "tag": "svc:gateway:unreachable"}
            for _, event in sent:
                assert {key: event[key] for key in expected} == expected
                assert not {"proj", "win", "sid"} & event.keys()
            async with asyncio.timeout(2.0):
                async for event in live:
                    if event.event == "message":
                        assert {key: event.data[key] for key in expected} == expected
                        assert event.data["type"] == "notification"
                        break
            assert listener_calls == []
        finally:
            bundle._unregister_live_sub(token)
            live.close()
            bundle.close()

    asyncio.run(check())
