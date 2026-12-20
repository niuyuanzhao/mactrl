# Gemini-Web2API v0.2.3, pinned to the Git commit verified below.
# saved-chats.patch uses saved chats with post-generation deletion for plain requests: Temporary
# Chat can return a different model despite echoing the requested model hash. The patch checks the
# served model name and logs it. Drop the patch once upstream provides equivalent behavior.
# account-email.patch exposes the stored identity when a client cannot bootstrap; drop it once
# the upstream admin account list identifies an expired account after restart.
# frame-trace.patch logs the shape of each upstream stream record before the first content event
# (non-empty field positions and heartbeat values, never text), to tell stalled turns from slow ones.
# stream-generate.patch adds the classic StreamGenerate transport next to the processSession
# WebChannel (GEMINI_GENERATE_TRANSPORT=stream_generate, or alternate to compare both). Request,
# model header and decoder are shared; only the wire differs.
# task-thinking.patch lets Task models send the requested thinking level (GEMINI_TASK_THINKING=open)
# instead of clamping to the Standard level the catalog lists; the model guard still checks the served name.
# When open, the catalog (admin /api/models and the public /v1 model lists) also reports the levels a
# Task model can then use: its chat model's levels plus the Task list.
# webui-status.patch resets the status to 200 before the admin UI handles an unmatched route: gin marks
# NoRoute 404 in advance and the static server does not always write a status (decompressed gzip assets,
# HEAD), so built assets came back 404 with their full body to clients that do not accept gzip.
# localized-names.patch lets the model guard accept the served model name in the account's UI language.
# The catalog is read in English, but answers report the name in the account language, so a Chinese-language
# account sees Helium under its Chinese name. The client reads the catalog once more in that language and
# matches rows by position key.
# auto-served-model.patch: Auto lets the site pick the answering model (3.5 Flash-Lite, Helium and so on), so the
# guard accepts any served model for Auto and its Task and Deep Research entries; named models stay guarded.
# media-first-event.patch exempts image, video and music tools from FIRST_EVENT_TIMEOUT like background jobs: their
# first content event is the finished media, so a music track that takes over two minutes is no longer cut off.
# claude-turn.patch keeps old Read screenshots out of new tasks, coalesces repeated task reminders,
# and puts the tool catalog before the current request. Drop when upstream preserves these boundaries.
# safety-400.patch classifies Gemini Web safety/filter blocks (stream:flag, stream:flag+text, input_blocked)
# as non-retryable ErrSafetyRefusal (no 4x internal regeneration), leaving transient error cards/overload text
# as retryable 502s, and surfaces them on /v1/messages as native Anthropic stop_reason="refusal" + stop_details
# so Claude Code displays the refusal banner without stripping optional API features.
# continuation-cache-usage.patch reports already-in-session context tokens as cached reads on continued
# turns (cache_read_input_tokens on Claude, cached_tokens on OpenAI, cachedContentTokenCount on Gemini)
# while keeping total context tracking unchanged, so downstream usage and pricing match API cache semantics.
# history-replay.patch adds explicit history-vs-current-turn framing on cold-start multi-turn replays,
# binds surviving attachments to deterministic turn-scoped filenames + manifest, and omits stale user images
# older than the immediately preceding user turn so Gemini Web does not hijack text turns to inspect old images.
# To upgrade, bump the commit and VERSION and re-check that all patches apply.

FROM --platform=$BUILDPLATFORM golang:1.27-trixie AS source
WORKDIR /src
RUN commit=6aff72e968ad8c3ca56d56286264b15eca31fdca \
    && git init -q \
    && git fetch -q --depth 1 https://github.com/Mag1cFall/Gemini-Web2API.git "$commit" \
    && test "$(git rev-parse FETCH_HEAD)" = "$commit" \
    && git checkout -q --detach FETCH_HEAD
COPY saved-chats.patch account-email.patch frame-trace.patch stream-generate.patch task-thinking.patch webui-status.patch localized-names.patch auto-served-model.patch media-first-event.patch claude-turn.patch safety-400.patch continuation-cache-usage.patch history-replay.patch /tmp/
RUN git apply /tmp/saved-chats.patch /tmp/account-email.patch /tmp/frame-trace.patch /tmp/stream-generate.patch /tmp/task-thinking.patch /tmp/webui-status.patch /tmp/localized-names.patch /tmp/auto-served-model.patch /tmp/media-first-event.patch /tmp/claude-turn.patch /tmp/safety-400.patch /tmp/continuation-cache-usage.patch /tmp/history-replay.patch

FROM --platform=$BUILDPLATFORM node:22-trixie-slim AS web
WORKDIR /src/web
RUN corepack enable
COPY --from=source /src/web/package.json /src/web/pnpm-lock.yaml ./
RUN --mount=type=cache,target=/pnpm-store pnpm install --frozen-lockfile --store-dir /pnpm-store
COPY --from=source /src/web/ ./
COPY --from=source /src/internal/i18n/messages/ /src/internal/i18n/messages/
RUN pnpm run build

FROM source AS build
ARG TARGETOS
ARG TARGETARCH
ARG VERSION=v0.2.3
RUN --mount=type=cache,target=/go/pkg/mod go mod download
COPY --from=web /src/internal/webui/dist internal/webui/dist
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH go build -tags nomsgpack -trimpath -ldflags="-s -w -X github.com/Mag1cFall/Gemini-Web2API/internal/app.version=${VERSION}" -o /out/gemini-web2api ./cmd/gemini-web2api

FROM debian:trixie-slim
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 1000 --user-group --home-dir /data --no-create-home gemini \
    && mkdir /data && chown gemini:gemini /data
COPY --from=build /out/gemini-web2api /usr/local/bin/gemini-web2api
WORKDIR /data
ENV LISTEN_ADDR=0.0.0.0:8007
EXPOSE 8007
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s \
    CMD ["bash", "-c", "exec 3<>/dev/tcp/127.0.0.1/${LISTEN_ADDR##*:} && printf 'GET /readyz HTTP/1.0\\r\\n\\r\\n' >&3 && head -n 1 <&3 | grep -q ' 200 '"]
# The projected script seeds /data/.env before the upstream entrypoint chowns it and drops privileges.
ENTRYPOINT ["/bin/sh", "/opt/gw2a-init/init-env.sh", "/bin/sh", "-c", "if [ \"$(id -u)\" = 0 ]; then chown -R gemini:gemini /data && exec setpriv --reuid=gemini --regid=gemini --init-groups \"$@\"; fi; exec \"$@\"", "entrypoint"]
CMD ["gemini-web2api", "--open-ui=false"]
