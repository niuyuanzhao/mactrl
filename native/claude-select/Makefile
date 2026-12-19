GO ?= go
BUILD_DIR ?= $(if $(CLAUDE_JOB_DIR),$(CLAUDE_JOB_DIR)/tmp/claude_select_build,$(TMPDIR))

.PHONY: all test
all:
	@test -n "$(BUILD_DIR)" || { printf '%s\n' 'Set BUILD_DIR to a directory outside the source tree.' >&2; exit 2; }
	@mkdir -p "$(BUILD_DIR)"
	CGO_ENABLED=0 $(GO) build -trimpath -ldflags="-s -w" -o "$(BUILD_DIR)/claude-select" .

test:
	CGO_ENABLED=0 $(GO) test -count=1 ./...
