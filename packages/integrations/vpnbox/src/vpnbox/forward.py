"""Byte relay used by the vpnbox daemon (standard library only, Python 3.9 compatible).

The daemon runs as root under /usr/bin/python3 from a root-owned staged copy, so
it cannot import the platform packages; this pump is its own minimal relay.
Two semantics are load-bearing: the connect timeout is cleared before relaying
(an idle interactive session must not time out), and EOF on one side only
shuts down the write half of the other socket (server-speaks-first protocols
with half-closing clients would otherwise lose the return stream).
"""

import socket
import sys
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


def handle(client, target_port):
    """Connect to 127.0.0.1:target_port and splice the client onto it."""
    try:
        target = socket.create_connection(("127.0.0.1", target_port), timeout=5)
    except OSError:
        client.close()
        return
    splice(client, target)


def serve(listener, target_port):
    """Accept connections forever and relay each to the target port."""
    while True:
        try:
            client, _ = listener.accept()
        except OSError:
            return
        threading.Thread(target=handle, args=(client, target_port), daemon=True).start()


def main(argv=None):
    """`forward.py --map IP:LISTEN_PORT:TARGET_PORT [...]` standalone relay."""
    args = list(sys.argv[1:] if argv is None else argv)
    maps = []
    while args:
        word = args.pop(0)
        if word != "--map" or not args:
            sys.exit("usage: forward.py --map IP:LISTEN_PORT:TARGET_PORT [...]")
        maps.append(args.pop(0))
    if not maps:
        sys.exit("usage: forward.py --map IP:LISTEN_PORT:TARGET_PORT [...]")
    threads = []
    for spec in maps:
        ip, listen_port, target_port = spec.rsplit(":", 2)
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((ip, int(listen_port)))
        listener.listen(64)
        threads.append(threading.Thread(target=serve, args=(listener, int(target_port)), daemon=True))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


if __name__ == "__main__":
    main()
