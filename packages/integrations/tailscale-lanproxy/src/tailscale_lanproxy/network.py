"""TCP relay and private destination admission for LAN forwarding."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
import ipaddress
from math import isfinite
import re
import socket

from mpcore.http_guard import ResolverFn

_PRIVATE_NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"))
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)


async def relay_stream_pair(
    reader_a: asyncio.StreamReader, writer_a: asyncio.StreamWriter,
    reader_b: asyncio.StreamReader, writer_b: asyncio.StreamWriter,
    *, idle_timeout: float = 60.0, chunk_size: int = 65536,
) -> None:
    """Relay raw TCP with independent FIN propagation and a shared inactivity deadline."""
    if isinstance(idle_timeout, bool) or not isfinite(idle_timeout) or idle_timeout <= 0:
        raise ValueError("idle_timeout must be positive and finite.")
    if type(chunk_size) is not int or chunk_size <= 0:
        raise ValueError("chunk_size must be a positive integer.")
    loop = asyncio.get_running_loop()
    writers = (writer_a, writer_b)
    tasks: list[asyncio.Task[None]] = []
    buffered = [0, 0]
    try:
        if not all(writer.can_write_eof() for writer in writers):
            raise ValueError("TCP relay requires transports with half-close support.")
        async with asyncio.timeout(idle_timeout) as idle:
            def refresh() -> None:
                idle.reschedule(loop.time() + idle_timeout)

            async def pump(reader: asyncio.StreamReader, target: int) -> None:
                writer = writers[target]
                while chunk := await reader.read(chunk_size):
                    writer.write(chunk)
                    buffered[target] = writer.transport.get_write_buffer_size()
                    refresh()
                    await writer.drain()
                writer.write_eof()
                refresh()

            async def finish() -> None:
                pending = set(tasks)
                while pending:
                    done, pending = await asyncio.wait(
                        pending, timeout=min(idle_timeout / 4, 0.1), return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in done:
                        task.result()
                    # drain() only observes watermarks, and wait_closed() only reports completion.
                    for index, writer in enumerate(writers):
                        size = writer.transport.get_write_buffer_size()
                        if size < buffered[index]:
                            refresh()
                        buffered[index] = size

            tasks = [asyncio.create_task(pump(reader_a, 1)), asyncio.create_task(pump(reader_b, 0))]
            await finish()
            for writer in writers:
                writer.close()
            tasks = [asyncio.create_task(writer.wait_closed()) for writer in writers]
            await finish()
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        for writer in writers:
            try:
                writer.transport.abort()
            except Exception as exc:
                loop.call_exception_handler({"message": "TCP relay transport abort failed.", "exception": exc})
        reaping = asyncio.gather(*tasks, return_exceptions=True)
        while not reaping.done():
            try:
                await asyncio.shield(reaping)
            except asyncio.CancelledError:
                # Keep reaping without replacing the original failure.
                continue
        raise


def _canonical_host(host: str) -> str:
    if not isinstance(host, str) or not host or "%" in host or not host.isascii():
        raise ValueError("Expected a DNS name or unscoped IP address.")
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        name = host.removesuffix(".").lower()
        if len(name) <= 253 and all(_DNS_LABEL.fullmatch(label) for label in name.split(".")):
            return name
        raise ValueError("Expected a DNS name or unscoped IP address.") from None


def _destination(host: str, port: int) -> tuple[str, int]:
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Destination port must be an integer from 1 through 65535.")
    return _canonical_host(host), port


def _private_ip(text: str) -> str:
    address = ipaddress.ip_address(text)
    if getattr(address, "scope_id", None) is not None or not any(address in network for network in _PRIVATE_NETWORKS):
        raise PermissionError("Destination is not a private-use IP address.")
    return str(address)


def _resolve(host: str) -> Iterable[str]:
    return (info[4][0] for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM))


class LanProxyAllowlist:
    """Authorize exact host/port pairs and return only dialable private IPs."""

    def __init__(self, destinations: Iterable[tuple[str, int]], *, resolver: ResolverFn = _resolve) -> None:
        self._destinations = frozenset(_destination(host, port) for host, port in destinations)
        self._resolver = resolver

    def validate(self, host: str, port: int) -> tuple[str, ...]:
        """Return the admitted numeric endpoints; callers must not re-resolve the hostname."""
        normalized = _destination(host, port)
        if normalized not in self._destinations:
            raise PermissionError("Destination is not on the LAN proxy allowlist.")
        name, _ = normalized
        try:
            ipaddress.ip_address(name)
        except ValueError:
            try:
                resolved = tuple(self._resolver(name))
            except OSError:
                raise PermissionError("LAN destination resolution failed.") from None
            try:
                addresses = tuple(dict.fromkeys(_private_ip(addr) for addr in resolved))
            except ValueError:
                raise PermissionError("LAN destination resolution returned an invalid address.") from None
            if not addresses:
                raise PermissionError("LAN destination resolution returned no addresses.")
            return addresses
        return (_private_ip(name),)
