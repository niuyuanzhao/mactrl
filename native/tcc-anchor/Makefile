CC ?= cc
BUILD_DIR ?= $(if $(CLAUDE_JOB_DIR),$(CLAUDE_JOB_DIR)/tmp/tcc_build,$(TMPDIR))

.PHONY: all
all:
	@test -n "$(BUILD_DIR)" || { printf '%s\n' 'Set BUILD_DIR to a directory outside the source tree.' >&2; exit 2; }
	@mkdir -p "$(BUILD_DIR)"
	$(CC) $(CPPFLAGS) $(CFLAGS) -std=c11 -Wall -Wextra -Werror $(LDFLAGS) -o "$(BUILD_DIR)/tcc-anchor" tcc_anchor.c
