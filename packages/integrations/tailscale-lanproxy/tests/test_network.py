"""Unit tests for LANProxy stream relay and private-IP allowlist."""

from __future__ import annotations

import asyncio

import pytest

from tailscale_lanproxy.network import LanProxyAllowlist, relay_stream_pair

_PUBLIC = "8.8.8.8"


async def _stream_pair():
    accepted = asyncio.get_running_loop().create_future()

    def accept(reader, writer):
        accepted.set_result((reader, writer))

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    try:
        client = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        return client, await accepted
    finally:
        server.close()


def test_relay_respects_half_close_and_closes_both_transports() -> None:
    async def exercise():
        (peer_a, send_a), (reader_a, writer_a) = await _stream_pair()
        (peer_b, send_b), (reader_b, writer_b) = await _stream_pair()
        relay = asyncio.create_task(relay_stream_pair(reader_a, writer_a, reader_b, writer_b, idle_timeout=1, chunk_size=2))
        try:
            send_a.write(b"request")
            send_a.write_eof()
            assert await peer_b.read() == b"request"
            assert not relay.done()
            send_b.write(b"response")
            send_b.write_eof()
            assert await peer_a.read() == b"response"
            await relay
            assert writer_a.is_closing() and writer_b.is_closing()
        finally:
            relay.cancel()
            await asyncio.gather(relay, return_exceptions=True)
            for writer in (send_a, send_b, writer_a, writer_b):
                writer.close()
            await asyncio.gather(*(writer.wait_closed() for writer in (send_a, send_b, writer_a, writer_b)))

    asyncio.run(asyncio.wait_for(exercise(), 5))


@pytest.mark.parametrize("cancel", [False, True])
def test_relay_closes_idle_or_cancelled_transports(cancel: bool) -> None:
    async def exercise():
        (peer_a, send_a), (reader_a, writer_a) = await _stream_pair()
        (peer_b, send_b), (reader_b, writer_b) = await _stream_pair()
        relay = asyncio.create_task(relay_stream_pair(reader_a, writer_a, reader_b, writer_b, idle_timeout=0.03))
        try:
            if cancel:
                send_a.write(b"ready")
                assert await peer_b.readexactly(5) == b"ready"
                relay.cancel()
            with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
                await relay
            assert writer_a.is_closing() and writer_b.is_closing()
            assert (await peer_a.read(), await peer_b.read()) == (b"", b"")
        finally:
            relay.cancel()
            await asyncio.gather(relay, return_exceptions=True)
            for writer in (send_a, send_b, writer_a, writer_b):
                writer.close()
            await asyncio.gather(*(writer.wait_closed() for writer in (send_a, send_b, writer_a, writer_b)))

    asyncio.run(asyncio.wait_for(exercise(), 5))


class _RelayReader:
    def __init__(self, *chunks):
        self._chunks = iter(chunks)

    async def read(self, size):
        return next(self._chunks, b"")


class _RelayWriter:
    def __init__(self):
        self.transport = self
        self.buffer = bytearray()
        self.received = bytearray()
        self.eof = asyncio.Event()
        self.closed = asyncio.Event()
        self.aborted = False
        self.waiter_reclaimed = asyncio.Event()

    def can_write_eof(self):
        return True

    def write(self, data):
        self.buffer.extend(data)

    async def drain(self):
        return None

    def get_write_buffer_size(self):
        return len(self.buffer)

    def write_eof(self):
        self.eof.set()

    def close(self):
        if not self.buffer:
            self.closed.set()

    def abort(self):
        self.aborted = True
        self.buffer.clear()
        self.closed.set()

    async def wait_closed(self):
        try:
            await self.closed.wait()
        finally:
            self.waiter_reclaimed.set()


def test_relay_drains_progressing_sub_watermark_buffer_after_eof() -> None:
    async def exercise():
        a, b = _RelayWriter(), _RelayWriter()
        payload = b"abcdef"

        async def deliver():
            while len(b.received) < len(payload):
                await asyncio.sleep(0.022)
                b.received.append(b.buffer.pop(0))
            if b.eof.is_set():
                b.closed.set()

        task = asyncio.create_task(deliver())
        try:
            await relay_stream_pair(_RelayReader(payload), a, _RelayReader(), b, idle_timeout=0.08)
            await task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert a.closed.is_set() and b.closed.is_set()
        assert b.received == payload
        assert not a.aborted and not b.aborted

    asyncio.run(asyncio.wait_for(exercise(), 3))


@pytest.mark.parametrize("failure", [None, OSError("transport failed")])
def test_relay_preserves_timeout_or_transport_error_with_pending_close(failure) -> None:
    async def exercise():
        a, b = _RelayWriter(), _RelayWriter()
        if failure is not None:
            async def drain():
                raise failure
            b.drain = drain

        async def stalled_close():
            try:
                await asyncio.Event().wait()
            finally:
                b.waiter_reclaimed.set()

        b.wait_closed = stalled_close
        with pytest.raises(TimeoutError if failure is None else OSError) as error:
            await relay_stream_pair(_RelayReader(b"unsent"), a, _RelayReader(), b, idle_timeout=0.03)
        if failure is not None:
            assert error.value is failure
        else:
            assert b.waiter_reclaimed.is_set()
        assert a.aborted and b.aborted

    asyncio.run(asyncio.wait_for(exercise(), 3))


def test_allowlist_checks_exact_pair_then_pins_private_resolution() -> None:
    def resolve(host):
        assert host == "relay.example.invalid"
        return ["10.1.2.3", "10.1.2.3", "fd00::4"]

    allowlist = LanProxyAllowlist([("Relay.Example.Invalid.", 443), ("fd00:0::1", 80)], resolver=resolve)
    assert allowlist.validate("relay.example.invalid", 443) == ("10.1.2.3", "fd00::4")
    assert allowlist.validate("fd00::1", 80) == ("fd00::1",)
    for host, port in [("10.1.2.3", 443), ("relay.example.invalid", 80), ("other.example.invalid", 443)]:
        with pytest.raises(PermissionError):
            allowlist.validate(host, port)


@pytest.mark.parametrize("port", [0, 65536, "443", True, 443.0])
def test_allowlist_rejects_malformed_ports(port) -> None:
    with pytest.raises(ValueError, match="port"):
        LanProxyAllowlist([("10.1.2.3", port)])
    with pytest.raises(ValueError, match="port"):
        LanProxyAllowlist([]).validate("10.1.2.3", port)


def test_allowlist_rejects_wildcards_public_literals_and_mixed_dns() -> None:
    with pytest.raises(ValueError):
        LanProxyAllowlist([("*.example.invalid", 443)])
    allowlist = LanProxyAllowlist([(_PUBLIC, 443), ("relay.example.invalid", 443)], resolver=lambda _: ["10.0.0.1", _PUBLIC])
    for host in (_PUBLIC, "relay.example.invalid"):
        with pytest.raises(PermissionError, match="private-use"):
            allowlist.validate(host, 443)
