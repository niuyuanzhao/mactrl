"""Byte relay used by the vpnbox daemon (standard library only, Python 3.9 compatible).

The daemon runs as root under /usr/bin/python3 from a root-owned staged copy, so
it cannot import the platform packages; this pump is its own minimal relay.
Two semantics are load-bearing: the connect timeout is cleared before relaying
(an idle interactive session must not time out), and EOF on one side only
shuts down the write half of the other socket (server-speaks-first protocols
with half-closing clients would otherwise lose the return stream).
"""

import socket
import threading


def pump(src, dst):
    """Copy bytes from src to dst until EOF, then half-close dst for writing."""
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def splice(client, target):
    """Relay both directions between two connected sockets and close both when done."""
    target.settimeout(None)
    client.settimeout(None)
    threads = [threading.Thread(target=pump, args=pair, daemon=True) for pair in ((client, target), (target, client))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for sock in (client, target):
        try:
            sock.close()
        except OSError:
            pass
