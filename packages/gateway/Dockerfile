FROM golang:1.26 AS yolonot
ENV CGO_ENABLED=0
ARG YOLONOT_LATEST_VER=""
RUN echo "yolonot_ver=${YOLONOT_LATEST_VER}" >/dev/null \
    && go install github.com/sezaakgun/yolonot@latest

FROM python:3.12-slim AS builder

WORKDIR /src
RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TIKTOKEN_CACHE_DIR=/opt/venv/share/tiktoken

COPY packages/core/pyproject.toml packages/core/pyproject.toml
COPY packages/core/src packages/core/src
COPY packages/gateway/pyproject.toml packages/gateway/pyproject.toml
COPY packages/gateway/src packages/gateway/src
COPY packages/gateway-harness/pyproject.toml packages/gateway-harness/pyproject.toml
COPY packages/gateway-harness/src packages/gateway-harness/src
COPY packages/gateway-offload/pyproject.toml packages/gateway-offload/pyproject.toml
COPY packages/gateway-offload/src packages/gateway-offload/src

# The runtime image always carries psycopg and both gateway plugins.
ARG INSTALL_EXTRAS="full"
RUN case "$INSTALL_EXTRAS" in \
        full) pip install --no-cache-dir ./packages/core ./packages/gateway-harness ./packages/gateway-offload "./packages/gateway[full]" ;; \
        *) echo "Unsupported INSTALL_EXTRAS" >&2; exit 1 ;; \
    esac \
    && python3 -c "import psycopg, mpgateway_harness, mpgateway_offload, mpgateway.release" \
    && mkdir -p "$TIKTOKEN_CACHE_DIR" \
    && python3 -c "import tiktoken; tiktoken.get_encoding('o200k_base')"

FROM python:3.12-slim

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TMPDIR=/data/tmp \
    TIKTOKEN_CACHE_DIR=/opt/venv/share/tiktoken

COPY --from=builder /opt/venv /opt/venv
COPY --from=yolonot /go/bin/yolonot /usr/local/bin/yolonot

WORKDIR /data
USER 65532:65532
EXPOSE 9223

CMD [ \
    "python3", "-m", "mpgateway", \
    "--routes", "/etc/mpgateway/routes.yaml", \
    "--settings-dir", "/etc/mpgateway", \
    "--data-dir", "/data", \
    "--host", "0.0.0.0", \
    "--port", "9223" \
]
