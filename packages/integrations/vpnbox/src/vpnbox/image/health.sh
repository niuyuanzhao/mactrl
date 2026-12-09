#!/bin/sh
# Probe the first forward's local listener: it exists only after tun0 is up and the target
# IP is pinned, so it is an accurate "tunnel usable" signal.
set -eu
first="${FORWARDS%%,*}"
lport="${first%%:*}"
exec socat -u OPEN:/dev/null "TCP:127.0.0.1:${lport},connect-timeout=3"
