#!/bin/sh
# Boxed AnyConnect VPN (openconnect). The full-tunnel routes exist only in this container's
# network namespace; host routes and DNS never change. Only the FORWARDS services are exposed.
#
# Environment (set by the vpnbox daemon from profiles.conf):
#   VPN_URL        bare server address (a group URL makes the second auth reply lose its path)
#   VPN_AUTHGROUP  login form group alias; empty selects the server default
#   FORWARDS       comma-separated local_port:target_host:target_port
#   KEEPALIVE_SEC  in-tunnel keepalive interval in seconds (default 240; 0 disables)
# stdin carries two lines, user name then password: never on disk, in env or in docker inspect.
#
# Each target is resolved once after the tunnel is up and its IP is pinned: round-robin
# hosts would otherwise send concurrent connections of one client to different nodes.
set -eu
: "${VPN_URL:?VPN_URL is required}"
: "${FORWARDS:?FORWARDS is required}"

IFS= read -r VPN_USER || VPN_USER=""
IFS= read -r VPN_PASS || VPN_PASS=""
if [ -z "$VPN_USER" ] || [ -z "$VPN_PASS" ]; then
    echo "[vpnbox] missing user name or password on stdin; the vpnbox daemon starts this container" >&2
    exit 1
fi

setup_forwards() {
    while ! ip link show tun0 >/dev/null 2>&1; do sleep 1; done
    OLDIFS=$IFS; IFS=','
    for f in $FORWARDS; do
        IFS=$OLDIFS
        lport="${f%%:*}"; rest="${f#*:}"; rhost="${rest%:*}"; rport="${rest##*:}"
        ip=""
        i=0
        while [ -z "$ip" ] && [ "$i" -lt 30 ]; do
            # IPv4 only: getent may list AAAA records first.
            ip="$(getent hosts "$rhost" 2>/dev/null \
                  | awk '$1 ~ /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$/ {print $1; exit}')"
            [ -z "$ip" ] && { sleep 1; i=$((i + 1)); }
        done
        [ -n "$ip" ] || { echo "[vpnbox] cannot resolve ${rhost}; skipping this forward" >&2; IFS=','; continue; }
        echo "[vpnbox] forward ready :${lport} -> ${rhost} (${ip}):${rport} (IP pinned)"
        socat "TCP-LISTEN:${lport},fork,reuseaddr" "TCP:${ip}:${rport}" &
        IFS=','
    done
    IFS=$OLDIFS
}
setup_forwards &

# Gateway idle timers count only user traffic; DPD and CSTP keepalives do not reset them.
# A DNS query for the first target through the tunnel is real traffic and leaves no trace
# on the target service. The absolute authentication lifetime still applies.
keepalive() {
    [ "${KEEPALIVE_SEC:-240}" -gt 0 ] || return 0
    while ! ip link show tun0 >/dev/null 2>&1; do sleep 1; done
    khost="${FORWARDS%%,*}"; khost="${khost#*:}"; khost="${khost%:*}"
    while :; do
        sleep "${KEEPALIVE_SEC:-240}"
        getent hosts "$khost" >/dev/null 2>&1 || echo "[vpnbox] keepalive lookup failed; retrying next interval" >&2
    done
}
keepalive &

# Only the password line is fed: after a failed login openconnect must find nothing else to
# read as a password, so the server's message reaches the dial log. exec keeps openconnect
# as PID 1 so docker stop's SIGTERM triggers a clean logout.
set -- --protocol=anyconnect --user="$VPN_USER" --passwd-on-stdin
if [ -n "${VPN_AUTHGROUP:-}" ]; then set -- "$@" --authgroup="$VPN_AUTHGROUP"; fi

exec openconnect "$@" "$VPN_URL" <<EOS
$VPN_PASS
EOS
