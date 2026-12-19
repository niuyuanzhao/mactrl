#!/usr/bin/env sh
# Unified isolated test runner for platform packages (Python, C, JavaScript, Go, Swift).
set -eu

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
PLATFORM_DIR=$(CDPATH='' cd -- "$SCRIPT_DIR/.." && pwd)
if [ -z "${PYTHON_BIN:-}" ]; then
    if python3 -m pytest --version >/dev/null 2>&1; then
        PYTHON_BIN=python3
    elif [ -x "${HOME:-}/.local/bin/python3" ] && "${HOME}/.local/bin/python3" -m pytest --version >/dev/null 2>&1; then
        PYTHON_BIN="${HOME}/.local/bin/python3"
    else
        PYTHON_BIN=python3
    fi
fi
if [ -z "${NODE_BIN:-}" ]; then
    if command -v node >/dev/null 2>&1; then
        NODE_BIN=node
    elif [ -x "${HOME:-}/.local/bin/node" ]; then
        NODE_BIN="${HOME}/.local/bin/node"
    else
        NODE_BIN=node
    fi
fi
SWIFT_BIN=${SWIFT_BIN:-swift}

cd "$PLATFORM_DIR"
if [ -z "${MP_TEST_LEAN_EXECUTABLE:-}" ] && [ -d "${HOME:-}/.elan/toolchains" ]; then
    real_lean=$(find "${HOME}/.elan/toolchains" -path '*/bin/lean' -type f 2>/dev/null | head -n 1 || true)
    if [ -n "$real_lean" ]; then
        export MP_TEST_LEAN_EXECUTABLE="$real_lean"
    fi
fi
"$PYTHON_BIN" -m pytest -v
"$NODE_BIN" --test packages/web/tests/*.test.mjs
go_img=""
swift_scratch=""
_cleanup() {
    if [ -n "$go_img" ]; then
        docker rmi -f "$go_img" >/dev/null 2>&1 || true
    fi
    if [ -n "$swift_scratch" ]; then
        rm -rf -- "$swift_scratch"
    fi
}
trap '_cleanup' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

if command -v go >/dev/null 2>&1; then
    (cd "$PLATFORM_DIR/native/frontdoor" && go vet ./... && go test -race -count=1 ./...)
    if [ "$(uname -s)" = Darwin ]; then
        (cd "$PLATFORM_DIR/native/claude-select" && CGO_ENABLED=0 go vet ./... && CGO_ENABLED=0 go test -race -count=1 ./...)
    fi
elif command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
    go_img="mp-frontdoor-test:$$"
    docker build --target build -t "$go_img" "$PLATFORM_DIR/native/frontdoor"
    docker run --rm "$go_img" sh -c 'go vet ./... && go test -race -count=1 ./...'
    docker rmi -f "$go_img" >/dev/null 2>&1 || true
    go_img=""
else
    echo "SKIP: neither go nor running docker daemon available (frontdoor Go tests run in Docker/CI)"
fi

if [ "$(uname -s)" = Darwin ] && command -v "$SWIFT_BIN" >/dev/null 2>&1; then
    swift_scratch=$(mktemp -d "${TMPDIR:-/tmp}/mp-swift-tests.XXXXXX")
    TMPDIR="$swift_scratch" "$SWIFT_BIN" test --package-path "$PLATFORM_DIR/packages/ios" --scratch-path "$swift_scratch/build"
else
    echo "SKIP: iOS voice Swift tests require macOS with Swift 6"
fi
