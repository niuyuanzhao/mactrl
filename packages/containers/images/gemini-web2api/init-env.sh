#!/bin/sh
# Seed /data/.env once, then hand off to the upstream privilege-dropping entrypoint.
set -eu
ENV_FILE=/data/.env

if [ -L "$ENV_FILE" ] || { [ -e "$ENV_FILE" ] && [ ! -f "$ENV_FILE" ]; }; then
    printf '%s\n' '[gemini-web2api-init] /data/.env must be a regular file' >&2
    exit 1
fi

if [ ! -s "$ENV_FILE" ]; then
    proxy_key="$(od -An -v -N32 -tx1 /dev/urandom | tr -d ' \n')"
    admin_password="$(od -An -v -N32 -tx1 /dev/urandom | tr -d ' \n')"
    if [ "${#proxy_key}" -ne 64 ] || [ "${#admin_password}" -ne 64 ]; then
        printf '%s\n' '[gemini-web2api-init] could not generate credentials' >&2
        exit 1
    fi
    tmp="$(mktemp "$ENV_FILE.init.XXXXXX")"
    trap 'rm -f "$tmp"' 0
    cat > "$tmp" <<ENVFILE
# Created on first start. The settings page can update this file.
GEMINI_AUTH_STATES=auth
LISTEN_ADDR=0.0.0.0:8007
PROXY_API_KEY=$proxy_key
ADMIN_AUTH_ENABLED=true
ADMIN_USERNAME=admin
ADMIN_PASSWORD=$admin_password
GEMINI_SAVE_HISTORY=false
GEMINI_PLAIN_TEMPORARY_CHAT=false
# Single account: follow-up turns continue the same web chat and send only the new messages.
GEMINI_CONTINUE_SESSION=true
# Up to 20 upstream requests per account. Turns of one web chat still run one at a time (per-conversation
# lock), so only different sessions overlap. Google limits burst volume per exit IP, not concurrency.
PER_ACCOUNT_CONCURRENCY=20
FIRST_EVENT_HEDGE=off
# Task models send the requested thinking level (Low=Standard, Medium, High) instead of the catalog's
# Standard-only clamp; the gateway maps each client effort tier to a level per request.
GEMINI_TASK_THINKING=open
# Fail an attempt with no upstream thinking, code or text event within 120 s so callers fall through.
FIRST_EVENT_TIMEOUT=120
LOG_LEVEL=info
LOG_FILE=true
LOG_MAX_TOTAL_MB=200
REQUEST_BODY_LOG=false
ENVFILE
    mv -f "$tmp" "$ENV_FILE"
    trap - 0
    printf '%s\n' '[gemini-web2api-init] created /data/.env'
fi
chmod 600 "$ENV_FILE"

exec "$@"
