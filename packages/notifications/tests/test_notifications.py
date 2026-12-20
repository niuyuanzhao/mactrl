import fcntl
import json
import socket
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import pytest

from mpcore import fs
from mpcore.credentials import CredentialBroker, SecretRef, SecretValue
from mpnotifications import NotificationRouter, TargetDelivery
from mpnotifications.router import endpoint_host


_HOST = "push.example.test"
_ENDPOINT = "https://push.example.test/private-test-endpoint"
_PUBLIC_IP = "93.184.216.34"
_SCOPE = "workspace-a"
_TEST_KEY = "fake-vapid-secret"


@pytest.fixture(autouse=True)
def _deny_network(monkeypatch):
    def denied(*args, **kwargs):
        pytest.fail("Tests cannot resolve live DNS or open network connections.")

    monkeypatch.setattr(socket, "getaddrinfo", denied)
    monkeypatch.setattr(socket.socket, "connect", denied)


@pytest.fixture
def router_factory(tmp_path):
    key_path = tmp_path / "vapid-test.txt"
    key_path.write_text(_TEST_KEY, encoding="utf-8")
    key_path.chmod(0o600)
    broker = CredentialBroker(env={})
    ref = SecretRef(name="vapid", source="plain_file", location=str(key_path))

    def make(**settings):
        return NotificationRouter(
            tmp_path / "push" / "subscriptions.json",
            broker,
            **({"resolver": lambda _: [_PUBLIC_IP], "vapid_ref": ref} | settings),
        )

    return make


def _subscribe(router, client="desktop", endpoint=_ENDPOINT, *, scope=_SCOPE):
    router.subscribe(client, endpoint, scope=scope, p256dh="fake-public-key", auth="fake-auth-secret")


def test_inactive_router_does_not_open_store_and_missing_sender_is_explicit(router_factory, tmp_path):
    router = router_factory()
    assert router.dispatch(_SCOPE, "unseen", {}).status == "no_targets"
    assert not (tmp_path / "push").exists()
    _subscribe(router)
    result = router.dispatch(_SCOPE, "bell", {})
    assert result.targets == (TargetDelivery("desktop", "sender_unavailable", host=_HOST),)
    assert not router.ack(result.notification_id, "desktop")
    assert router.unsubscribe("desktop", scope=_SCOPE)
    assert not router.unsubscribe("desktop", scope=_SCOPE)


def test_atomic_private_store_preserves_prior_state_on_replace_failure(router_factory, tmp_path, monkeypatch):
    path = tmp_path / "push" / "subscriptions.json"
    router = router_factory()
    _subscribe(router)
    before = path.read_bytes()
    assert path.stat().st_mode & 0o7777 == 0o600
    assert _TEST_KEY.encode() not in before
    real_replace = fs.os.replace

    def reject_subscription_replace(source, target):
        if Path(target) != path:
            return real_replace(source, target)
        assert Path(source).stat().st_mode & 0o7777 == 0o600
        assert json.loads(Path(source).read_bytes())[_SCOPE]["mobile"]["endpoint"] == _ENDPOINT
        raise OSError("simulated replace failure")

    monkeypatch.setattr(fs.os, "replace", reject_subscription_replace)
    with pytest.raises(OSError, match="simulated replace failure"):
        _subscribe(router, "mobile")
    assert path.read_bytes() == before
    assert not list(path.parent.glob("*.tmp"))


def test_store_rejects_insecure_mode_symlinks_and_malformed_rows(router_factory, tmp_path):
    path = tmp_path / "push" / "subscriptions.json"
    router = router_factory()
    _subscribe(router)
    before = path.read_bytes()
    path.chmod(0o644)
    with pytest.raises(PermissionError, match="expected 0o600"):
        router.dispatch(_SCOPE, "bell", {})
    with pytest.raises(PermissionError, match="expected 0o600"):
        _subscribe(router)
    assert path.read_bytes() == before

    alternate = tmp_path / "outside.json"
    path.rename(alternate)
    path.symlink_to(alternate)
    with pytest.raises(ValueError, match="refuses symlink"):
        router.unsubscribe("desktop", scope=_SCOPE)
    assert alternate.read_bytes() == before
    path.unlink()
    path.write_bytes(b'{"SecretEndpoint":[] }')
    path.chmod(0o600)
    with pytest.raises(ValueError, match=r"^Malformed push subscription store\.$"):
        _subscribe(router)
    assert path.read_bytes() == b'{"SecretEndpoint":[] }'


def test_registry_rmw_holds_companion_lock_during_read(router_factory, tmp_path, monkeypatch):
    from mpnotifications import router as implementation

    read = implementation._read_registry
    lock_path = tmp_path / "push" / ".subscriptions.json.lock"
    router = router_factory()
    _subscribe(router)

    def locked_read(path):
        with lock_path.open("rb") as handle, pytest.raises(BlockingIOError):
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return read(path)

    monkeypatch.setattr(implementation, "_read_registry", locked_read)
    _subscribe(router, "mobile")
    assert router.unsubscribe("desktop", scope=_SCOPE)


def test_cross_router_updates_keep_both_writers_and_respect_scope(router_factory):
    first, second = router_factory(), router_factory()
    barrier = threading.Barrier(2, timeout=3)

    def subscribe(router, client, scope):
        barrier.wait()
        _subscribe(router, client, scope=scope)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(subscribe, first, "desktop", _SCOPE)
        b = pool.submit(subscribe, second, "mobile", "workspace-b")
        a.result(timeout=3)
        b.result(timeout=3)
    assert first.dispatch(_SCOPE, "bell", {}).targets == (TargetDelivery("desktop", "sender_unavailable", host=_HOST),)
    assert second.dispatch("workspace-b", "bell", {}).targets == (TargetDelivery("mobile", "sender_unavailable", host=_HOST),)
    assert first.dispatch(_SCOPE, "other", {}, client_ids={"mobile"}).status == "no_targets"
    assert second.unsubscribe("desktop", scope=_SCOPE)
    assert first.dispatch(_SCOPE, "other", {}).status == "no_targets"


@pytest.mark.parametrize(
    "endpoint, addresses",
    [
        ("http://push.example.test/secret", [_PUBLIC_IP]),
        ("https://user:password@push.example.test/secret", [_PUBLIC_IP]),
        ("https://push.example.test:bogus/secret", [_PUBLIC_IP]),
        ("https://push.example.test/secret#fragment", [_PUBLIC_IP]),
        ("https://push.example.test\\path/secret", [_PUBLIC_IP]),
        ("https://push.example.test/secret", [_PUBLIC_IP, "::1"]),
        ("https://push.example.test/secret", []),
        ("https://push.example.test/secret", ["not-a-number"]),
        ("https://127.0.0.1/secret", [_PUBLIC_IP]),
        ("https://[::ffff:127.0.0.1]/secret", [_PUBLIC_IP]),
        pytest.param("https://[fec0::1]/secret", [_PUBLIC_IP], id="site-local-literal"),
        pytest.param("https://push.example.test/secret", [_PUBLIC_IP, "fec0::1"], id="site-local-dns"),
    ],
)
def test_subscribe_rejects_non_https_or_unsafe_endpoint_without_echo(router_factory, tmp_path, endpoint, addresses):
    router = router_factory(resolver=lambda _: addresses)
    with pytest.raises(ValueError, match=r"^Push endpoint is not permitted\.$"):
        _subscribe(router, endpoint=endpoint)
    assert not (tmp_path / "push").exists()


@pytest.mark.parametrize("blocked_ip", ["169.254.169.254", "fec0::1"])
def test_send_revalidates_resolution_and_preserves_blocked_subscription(router_factory, blocked_ip):
    seen = []
    addresses = [_PUBLIC_IP]

    def send(sub, data, key, allowed):
        seen.append((sub, json.loads(data), key.reveal(), allowed))
        return 201

    router = router_factory(sender=send, resolver=lambda _: addresses)
    _subscribe(router)
    addresses.append(blocked_ip)
    blocked = router.dispatch(_SCOPE, "bell-1", {})
    assert blocked.targets == (TargetDelivery("desktop", "blocked_endpoint", host=_HOST),)
    assert not seen
    assert not router.ack(blocked.notification_id, "desktop")

    addresses[:] = ["1.1.1.1"]
    sent = router.dispatch(_SCOPE, "bell-2", {"body": "Ready", "notification_id": "not-authoritative"})
    assert sent.targets == (TargetDelivery("desktop", "accepted", 201, host=_HOST),)
    assert seen == [(
        {"endpoint": _ENDPOINT, "keys": {"p256dh": "fake-public-key", "auth": "fake-auth-secret"}},
        {"id": sent.notification_id, "notification_id": sent.notification_id, "scope": _SCOPE,
         "event_id": "bell-2", "body": "Ready"},
        _TEST_KEY,
        ("1.1.1.1",),
    )]
    assert _ENDPOINT not in repr(sent)
    assert _TEST_KEY not in repr(sent)


def test_broker_failures_and_transport_exceptions_do_not_leak_or_retire(router_factory, tmp_path, caplog):
    called = []

    def send(sub, data, key, allowed):
        called.append(key)
        raise TimeoutError(f"{sub['endpoint']} {key.reveal()} HTTP 410")

    weak_mode = tmp_path / "vapid-test.txt"
    weak_mode.chmod(0o644)
    router = router_factory(sender=send)
    _subscribe(router)
    failed = router.dispatch(_SCOPE, "before-key", {})
    assert failed.targets == (TargetDelivery("desktop", "credential_error", host=_HOST),)
    assert called == []
    weak_mode.chmod(0o600)
    failed = router.dispatch(_SCOPE, "after-key", {})
    assert failed.targets == (TargetDelivery("desktop", "transport_error", host=_HOST),)
    assert len(called) == 1 and isinstance(called[0], SecretValue)
    assert not router.ack(failed.notification_id, "desktop")
    assert router.unsubscribe("desktop", scope=_SCOPE)
    assert not caplog.records
    assert _ENDPOINT not in repr(failed)
    assert _TEST_KEY not in repr(failed)


@pytest.mark.parametrize(
    "status, retire_on_404, result",
    [
        (301, True, "http_error"),
        (401, True, "http_error"),
        (404, False, "http_error"),
        (404, True, "retired"),
        (410, False, "retired"),
        (429, True, "http_error"),
        (500, True, "http_error"),
        (503, True, "http_error"),
        ("410", True, "transport_error"),
        (True, True, "transport_error"),
    ],
)
def test_only_definitive_gone_status_retires(router_factory, status, retire_on_404, result):
    router = router_factory(sender=lambda *_: status, retire_on_404=retire_on_404, target_cooldown_s=0)
    _subscribe(router)
    receipt = router.dispatch(_SCOPE, "bell", {})
    assert receipt.targets == (TargetDelivery("desktop", result, status if type(status) is int else None, host=_HOST),)
    assert not router.ack(receipt.notification_id, "desktop")
    assert router.unsubscribe("desktop", scope=_SCOPE) == (result != "retired")


def test_retirement_does_not_remove_identical_new_subscription(router_factory):
    started = threading.Event()
    replaced = threading.Event()

    def send(*_):
        started.set()
        assert replaced.wait(timeout=3)
        return 410

    router = router_factory(sender=send)
    _subscribe(router)
    with ThreadPoolExecutor(max_workers=1) as pool:
        delivery = pool.submit(router.dispatch, _SCOPE, "bell", {})
        assert started.wait(timeout=3)
        other = router_factory()
        _subscribe(other)
        replaced.set()
        result = delivery.result(timeout=3)
    assert result.targets == (TargetDelivery("desktop", "stale_subscription", 410, host=_HOST),)
    assert other.unsubscribe("desktop", scope=_SCOPE)


def test_missing_vapid_reference_never_calls_sender(router_factory):
    router = router_factory(sender=lambda *_: pytest.fail("No credentials were configured."), vapid_ref=None)
    _subscribe(router)
    assert router.dispatch(_SCOPE, "bell", {}).targets == (TargetDelivery("desktop", "credential_unavailable", host=_HOST),)


def test_scoped_dedup_and_target_cooldowns_use_separate_windows(router_factory):
    now = 100.0
    sent = []

    def send(sub, *_):
        sent.append(sub["endpoint"])
        return 202

    router = router_factory(sender=send, clock=lambda: now, dedup_window_s=30, target_cooldown_s=5)
    _subscribe(router)
    _subscribe(router, "mobile", "https://push.example.test/another")
    _subscribe(router, "other-audience", scope="workspace-b")
    first = router.dispatch(_SCOPE, "bell-1", {}, client_ids={"desktop"})
    assert first.targets == (TargetDelivery("desktop", "accepted", 202, host=_HOST),)
    assert router.dispatch(_SCOPE, "bell-1", {}, client_ids={"mobile"}).status == "deduplicated"
    second = router.dispatch("workspace-b", "bell-1", {})
    assert second.targets == (TargetDelivery("other-audience", "cooldown", host=_HOST),)

    now += 4.999
    next_event = router.dispatch(_SCOPE, "bell-2", {})
    assert next_event.targets == (TargetDelivery("desktop", "cooldown", host=_HOST), TargetDelivery("mobile", "accepted", 202, host=_HOST))
    now = 105.0
    on_boundary = router.dispatch(_SCOPE, "bell-3", {})
    assert on_boundary.targets == (TargetDelivery("desktop", "accepted", 202, host=_HOST), TargetDelivery("mobile", "cooldown", host=_HOST))
    now = 130.0
    assert router.dispatch(_SCOPE, "bell-1", {}).status == "dispatched"
    assert sent.count(_ENDPOINT) == 3


def test_target_cooldown_canonicalizes_authority_without_rewriting_endpoint(router_factory):
    now = 100.0
    sent = []

    def send(sub, *_):
        sent.append(sub["endpoint"])
        return 202

    original = "HTTPS://PuSh.Example.Test:443/Notify%2f?token=A%2Bb&sig=%2f"
    equivalent = "https://push.example.test/Notify%2f?token=A%2Bb&sig=%2f"
    distinct = {
        "other-port": "https://push.example.test:8443/Notify%2f?token=A%2Bb&sig=%2f",
        "other-host": "https://other.example.test/Notify%2f?token=A%2Bb&sig=%2f",
        "other-path": "https://push.example.test/Notify%2F?token=A%2Bb&sig=%2f",
        "other-query": "https://push.example.test/Notify%2f?sig=%2f&token=A%2Bb",
        "no-query": "https://push.example.test/Notify%2f",
        "empty-query": "https://push.example.test/Notify%2f?",
    }
    router = router_factory(sender=send, clock=lambda: now)
    _subscribe(router, "original", original)
    _subscribe(router, "equivalent", equivalent)
    for client, endpoint in distinct.items():
        _subscribe(router, client, endpoint)

    dispatch = router.dispatch(_SCOPE, "first", {})
    assert dispatch.targets == (
        TargetDelivery("original", "accepted", 202, host=_HOST),
        TargetDelivery("equivalent", "cooldown", host=_HOST),
        *(TargetDelivery(client, "accepted", 202, host="other.example.test" if client == "other-host" else _HOST)
          for client in distinct),
    )
    assert sent == [original, *distinct.values()]
    now = 105.0
    dispatch = router.dispatch(_SCOPE, "second", {}, client_ids={"equivalent"})
    assert dispatch.targets == (TargetDelivery("equivalent", "accepted", 202, host=_HOST),)
    assert sent[-1] == equivalent


def test_concurrent_same_event_has_one_sender(router_factory):
    started = threading.Event()
    replayed = threading.Event()

    def send(*_):
        started.set()
        assert replayed.wait(timeout=3)
        return 201

    router = router_factory(sender=send, target_cooldown_s=0)
    _subscribe(router)
    with ThreadPoolExecutor(max_workers=1) as pool:
        inflight = pool.submit(router.dispatch, _SCOPE, "bell", {})
        assert started.wait(timeout=3)
        try:
            assert router.dispatch(_SCOPE, "bell", {}).status == "deduplicated"
        finally:
            replayed.set()
        assert inflight.result(timeout=3).targets == (TargetDelivery("desktop", "accepted", 201, host=_HOST),)


def test_ack_is_explicit_single_use_and_scoped_to_each_notification_and_client(router_factory):
    now = 100.0
    router = router_factory(sender=lambda *_: 201, clock=lambda: now, target_cooldown_s=0)
    _subscribe(router)
    _subscribe(router, "mobile", "https://push.example.test/another")
    first = router.dispatch(_SCOPE, "first", {})
    second = router.dispatch(_SCOPE, "second", {}, client_ids={"desktop"})
    assert not router.ack("unissued", "desktop")
    assert not router.ack(second.notification_id, "mobile")
    assert router.ack(first.notification_id, "desktop")
    assert not router.ack(first.notification_id, "desktop")
    assert router.ack(second.notification_id, "desktop")
    assert router.ack(first.notification_id, "mobile")
    assert not router.ack(first.notification_id, "mobile")
    expired = router.dispatch(_SCOPE, "expire", {}, client_ids={"mobile"})
    now += 86_400
    assert not router.ack(expired.notification_id, "mobile")


def test_expired_ack_does_not_reopen_after_clock_rollback(router_factory):
    now = 100.0
    router = router_factory(sender=lambda *_: 201, clock=lambda: now, target_cooldown_s=0)
    _subscribe(router)
    expired = router.dispatch(_SCOPE, "first", {})
    assert expired.targets == (TargetDelivery("desktop", "accepted", 201, host=_HOST),)
    now += 86_400
    assert not router.ack(expired.notification_id, "desktop")
    now = 100.0
    assert not router.ack(expired.notification_id, "desktop")
    fresh = router.dispatch(_SCOPE, "second", {})
    assert fresh.targets == (TargetDelivery("desktop", "accepted", 201, host=_HOST),)
    assert router.ack(fresh.notification_id, "desktop")


@pytest.mark.parametrize(
    "response, result, http_status, evidence_status",
    [
        (200, "accepted", 200, "used"),
        (299, "accepted", 299, "used"),
        (300, "http_error", 300, "missing"),
        (410, "retired", 410, "missing"),
        (500, "http_error", 500, "missing"),
        ("201", "transport_error", None, "missing"),
        (TimeoutError, "transport_error", None, "missing"),
    ],
)
def test_inflight_ack_is_single_use_and_committed_only_on_success(
    router_factory, response, result, http_status, evidence_status
):
    published = Future()
    finish = threading.Event()

    def send(_, body, *_args):
        published.set_result(json.loads(body)["notification_id"])
        if not finish.wait(timeout=3):
            pytest.fail("Sender was not released by the test.")
        if response is TimeoutError:
            raise TimeoutError("simulated send failure")
        return response

    router = router_factory(sender=send)
    _subscribe(router)
    with ThreadPoolExecutor(max_workers=2) as pool:
        delivery = pool.submit(router.dispatch, _SCOPE, "bell", {})
        try:
            notification_id = published.result(timeout=3)
            assert not pool.submit(router.ack, notification_id, "mobile").result(timeout=3)
            assert pool.submit(router.ack, notification_id, "desktop").result(timeout=3)
            assert not pool.submit(router.ack, notification_id, "desktop").result(timeout=3)
            key = json.dumps([notification_id, "desktop"])
            assert router._acks.match("push_ack", key, True).status == "missing"
        finally:
            finish.set()
        receipt = delivery.result(timeout=3)

    assert receipt.notification_id == notification_id
    assert receipt.targets == (TargetDelivery("desktop", result, http_status, host=_HOST),)
    assert not router.ack(notification_id, "desktop")
    assert router._acks.match("push_ack", key, True).status == evidence_status
    assert not router._inflight_acks


def test_reserved_ack_capacity_is_not_stolen_by_other_sends(router_factory, monkeypatch):
    from mpnotifications import router as implementation

    monkeypatch.setattr(implementation, "_ACK_CAPACITY", 1)
    now = 100.0
    published = Future()
    finish = threading.Event()
    opportunistic_acks = []

    def send(_, body, *_args):
        payload = json.loads(body)
        notification_id = payload["notification_id"]
        if payload["event_id"] == "first":
            published.set_result(notification_id)
            if not finish.wait(timeout=3):
                pytest.fail("Sender was not released by the test.")
        else:
            opportunistic_acks.append(router.ack(notification_id, "desktop"))
        return 201

    router = router_factory(sender=send, clock=lambda: now, target_cooldown_s=0)
    _subscribe(router)
    with ThreadPoolExecutor(max_workers=2) as pool:
        delivery = pool.submit(router.dispatch, _SCOPE, "first", {})
        try:
            notification_id = published.result(timeout=3)
            assert pool.submit(router.ack, notification_id, "desktop").result(timeout=3)
            other = pool.submit(router.dispatch, _SCOPE, "second", {}).result(timeout=3)
            assert other.targets == (TargetDelivery("desktop", "ack_unavailable", host=_HOST),)
            assert opportunistic_acks == []
        finally:
            finish.set()
        assert delivery.result(timeout=3).targets == (TargetDelivery("desktop", "accepted", 201, host=_HOST),)

    assert not router.ack(notification_id, "desktop")
    assert not router.ack(other.notification_id, "desktop")
    now += 86_400
    recovered = router.dispatch(_SCOPE, "third", {})
    assert recovered.targets == (TargetDelivery("desktop", "accepted", 201, host=_HOST),)
    assert opportunistic_acks == [True]
    assert not router.ack(recovered.notification_id, "desktop")


def test_endpoint_host_masks_path_credentials_and_query():
    assert endpoint_host("HTTPS://fake-user:fake-password@Web.Push.Apple.Com:443/private?auth=fake-token") == "web.push.apple.com"
    assert endpoint_host("https://wns2-ch1p.notify.windows.com/private") == "wns2-ch1p.notify.windows.com"
    assert endpoint_host("unexpected/path") == ""
    assert endpoint_host("https://[invalid/private") == ""


def test_rotation_failure_keeps_old_subscription_and_scope(router_factory, monkeypatch):
    from mpnotifications import router as implementation

    router = router_factory(sender=lambda *_: 201, target_cooldown_s=0)
    _subscribe(router, "old")
    _subscribe(router, "old", scope="another-scope")

    def fail(*_):
        raise OSError("simulated write failure")

    new_endpoint = "https://web.push.apple.com/another"
    with monkeypatch.context() as patch:
        patch.setattr(implementation, "_write_registry", fail)
        with pytest.raises(OSError):
            router.replace_subscription("new", new_endpoint, scope=_SCOPE, p256dh="fake-key", auth="fake-auth",
                                        previous_client_id="old")
    assert router.dispatch(_SCOPE, "verify", {}).targets == (TargetDelivery("old", "accepted", 201, host=_HOST),)
    assert router.replace_subscription("new", new_endpoint, scope=_SCOPE, p256dh="fake-key", auth="fake-auth",
                                       previous_client_id="old") is True
    assert router.dispatch(_SCOPE, "verify-new", {}).targets == (
        TargetDelivery("new", "accepted", 201, host="web.push.apple.com"),
    )
    assert router.count("another-scope") == 1


def test_sender_rejection_exposes_only_recognized_provider_reason(router_factory):
    fake_detail = {"reason": "Unregistered", "endpoint": _ENDPOINT, "auth": "fake-auth-secret"}
    router = router_factory(sender=lambda *_: (500, json.dumps(fake_detail)), target_cooldown_s=0)
    _subscribe(router)
    receipt = router.dispatch(_SCOPE, "stub-event", {})
    assert receipt.targets[0].detail == '{"reason":"Unregistered"}'
    fake_detail["reason"] = _ENDPOINT
    receipt = router.dispatch(_SCOPE, "other-event", {})
    assert receipt.targets[0].detail == ""
