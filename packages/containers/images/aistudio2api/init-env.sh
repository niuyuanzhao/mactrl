#!/bin/sh
# Container entrypoint: create /data/.env on first start, then exec the original command.
#
# The file is written only when it is absent or empty: the AIStudio2API settings page saves its
# changes back to it, so rewriting it would discard them. PROXY_API_KEY and ADMIN_PASSWORD live
# only in this 0600 file; they are never printed.
set -eu
ENV_FILE=/data/.env
umask 077

if [ ! -s "$ENV_FILE" ]; then
    tmp="$ENV_FILE.init.$$"
    proxy_key="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
    admin_password="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
    cat > "$tmp" <<ENVFILE
# Created on first start; the AIStudio2API settings page owns it afterwards.
AISTUDIO_AUTH_STATES=auth
# Listen on all container interfaces; Compose publishes the port on host loopback only.
LISTEN_ADDR=0.0.0.0:2048
PREVIEW_LISTEN_ADDR=0.0.0.0:2050
PROXY_API_KEY=$proxy_key
AUTO_START=true
REQUEST_BODY_LOG=false
LOG_FILE=true
LOG_MAX_TOTAL_MB=200
# Requests from the Docker network are not loopback; the admin API needs explicit credentials.
ADMIN_AUTH_ENABLED=true
ADMIN_USERNAME=admin
ADMIN_PASSWORD=$admin_password
# Risk controls: one request per account, Playground channel only, no hedged requests.
PER_ACCOUNT_CONCURRENCY=1
ROUTING_STRATEGY=round-robin
UPSTREAM_CHANNELS=playground
FIRST_EVENT_HEDGE=off
WAA_BACKEND=spidermonkey
DISCOVER_HIDDEN_MODELS=false
ENVFILE
    chmod 600 "$tmp"
    mv "$tmp" "$ENV_FILE"
    echo "[aistudio2api-init] created $ENV_FILE (secrets not printed)"
fi
chmod 600 "$ENV_FILE" || echo "[aistudio2api-init] warning: could not set mode 600 on $ENV_FILE" >&2

exec "$@"
