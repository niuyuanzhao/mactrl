package main

import (
	"testing"
	"time"
)

func TestPrivateServerNeverRestartsTheLiveOne(t *testing.T) {
	ticks, interval, old := anchorWaitTicks, anchorWaitInterval, launchctlRunFunc
	defer func() { anchorWaitTicks, anchorWaitInterval, launchctlRunFunc = ticks, interval, old }()
	anchorWaitTicks, anchorWaitInterval = 1, time.Millisecond
	labels := "org.example.tmux,org.example.workspace"
	for name, c := range map[string]struct {
		socket, path string
		env          map[string]string
		restarts     bool
	}{
		"live socket":                      {defaultSocket, "", map[string]string{"MPCLAUDE_ANCHOR_LABELS": labels}, true},
		"private name, inherited labels":   {"mps11_1", "", map[string]string{"MPCLAUDE_ANCHOR_LABELS": labels, "TMUX_TMPDIR": "/tmp/x"}, false},
		"private folder, inherited labels": {defaultSocket, "", map[string]string{"MPCLAUDE_ANCHOR_LABELS": labels, "TMUX_TMPDIR": "/tmp/x"}, false},
		"private path, inherited labels":   {"", "/tmp/x/s", map[string]string{"MPCLAUDE_ANCHOR_LABELS": labels}, false},
		"labels of another named socket":   {"menu", "", map[string]string{"MPCLAUDE_ANCHOR_LABELS": labels, "MPCLAUDE_TMUX_SOCKET": "menu"}, true},
	} {
		killed := false
		launchctlRunFunc = func(argv []string) ProcResult {
			killed = killed || argv[1] == "kill"
			return ProcResult{Stdout: []byte("{\n  \"PID\" = 555;\n};\n")}
		}
		ctx := newTestCtx(t, func([]string) ProcResult { return ProcResult{ReturnCode: 1} }, nil)
		ctx.Tmux.SocketName, ctx.Tmux.SocketPath = c.socket, c.path
		ensureTmuxAnchor(ctx, c.env)
		if killed != c.restarts {
			t.Errorf("%s: live server restarted = %v, want %v", name, killed, c.restarts)
		}
	}
}
