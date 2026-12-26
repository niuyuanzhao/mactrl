// Unit tests for tmux operations, WebUI panel & shell routing, and Unix-socket refresh server.
package main

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

type fakeStep struct {
	match func(args []string) bool
	res   ProcResult
}

type scriptedRunner struct {
	t     *testing.T
	calls [][]string
	steps []fakeStep
}

func (r *scriptedRunner) fn(argv []string) ProcResult {
	r.calls = append(r.calls, append([]string(nil), argv...))
	// Strip binary + socket flag (-L sock or -S path)
	args := argv
	if len(args) >= 3 && (args[1] == "-L" || args[1] == "-S") {
		args = args[3:]
	}
	for i := range r.steps {
		if r.steps[i].match(args) {
			res := r.steps[i].res
			res.Argv = append([]string(nil), argv...)
			return res
		}
	}
	return ProcResult{Argv: argv, ReturnCode: 0}
}

func matchCmd(verb string) func([]string) bool {
	return func(args []string) bool {
		return len(args) > 0 && args[0] == verb
	}
}

func matchPrefix(prefix ...string) func([]string) bool {
	return func(args []string) bool {
		if len(args) < len(prefix) {
			return false
		}
		for i, p := range prefix {
			if args[i] != p {
				return false
			}
		}
		return true
	}
}

func newTestCtx(t *testing.T, runner RunnerFunc, env map[string]string) *SelectContext {
	t.Helper()
	home := t.TempDir()
	claudeDir := filepath.Join(home, ".claude")
	stateDir := filepath.Join(home, "state")
	if err := os.MkdirAll(claudeDir, 0o755); err != nil {
		t.Fatal(err)
	}
	tm, err := NewSelectTmux("/usr/bin/tmux", "claude", "", runner)
	if err != nil {
		t.Fatal(err)
	}
	envCopy := map[string]string{"HOME": home}
	for k, v := range env {
		envCopy[k] = v
	}
	return &SelectContext{
		Tmux:         tm,
		SelfArgv:     []string{"/opt/bin/claude-select"},
		ClaudeDir:    claudeDir,
		ToolsFile:    filepath.Join(home, "tools.txt"),
		ToolsRepo:    home,
		Home:         home,
		StateDir:     stateDir,
		Session:      codeSession,
		ShellSession: shellSession,
		Env:          envCopy,
	}
}

func TestNewSelectTmuxValidation(t *testing.T) {
	if _, err := NewSelectTmux("", "claude", "", nil); err == nil {
		t.Fatal("expected error for empty tmuxBin")
	}
	if _, err := NewSelectTmux("-bad", "claude", "", nil); err == nil {
		t.Fatal("expected error for flag-like tmuxBin")
	}
	if _, err := NewSelectTmux("/usr/bin/tmux\n", "claude", "", nil); err == nil {
		t.Fatal("expected error for control char in tmuxBin")
	}
	if _, err := NewSelectTmux("/usr/bin/tmux", "bad sock!", "", nil); err == nil {
		t.Fatal("expected error for invalid socket name")
	}
	if _, err := NewSelectTmux("/usr/bin/tmux", "", "relative/sock", nil); err == nil {
		t.Fatal("expected error for relative socket path")
	}

	tm, err := NewSelectTmux("/usr/bin/tmux", "", "/tmp/test.sock", nil)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	argv, err := tm.buildArgv([]string{"list-windows"})
	if err != nil {
		t.Fatalf("Argv failed: %v", err)
	}
	want := []string{"/usr/bin/tmux", "-S", "/tmp/test.sock", "list-windows"}
	if !reflect.DeepEqual(argv, want) {
		t.Fatalf("Argv = %v, want %v", argv, want)
	}
}

func TestEscapeTmuxArg(t *testing.T) {
	cases := []struct {
		in      string
		want    string
		wantErr bool
	}{
		{"plain", "plain", false},
		{"", "", false},
		{";", `\;`, false},
		{"hello;", `hello\;`, false},
		{"a;b", "a;b", false},
		{"bad\x00arg", "", true},
	}
	for _, tc := range cases {
		got, err := escapeTmuxArg(tc.in)
		if (err != nil) != tc.wantErr {
			t.Fatalf("escapeTmuxArg(%q) err=%v wantErr=%v", tc.in, err, tc.wantErr)
		}
		if got != tc.want {
			t.Fatalf("escapeTmuxArg(%q) = %q, want %q", tc.in, got, tc.want)
		}
	}
}

func TestPopupGeometry(t *testing.T) {
	w, h, x, y := popupGeometry(80, 30)
	if w != "100%" || h != "100%" || x != "0" || y != "0" {
		t.Fatalf("narrow geometry = (%s,%s,%s,%s)", w, h, x, y)
	}

	w, h, x, y = popupGeometry(140, 40)
	if w != "136" || h != "36" || x != "2" || y != "2" {
		t.Fatalf("medium geometry = (%s,%s,%s,%s)", w, h, x, y)
	}

	w, h, x, y = popupGeometry(260, 60)
	if w != "200" || h != "56" || x != "30" || y != "2" {
		t.Fatalf("wide geometry = (%s,%s,%s,%s)", w, h, x, y)
	}

	w, h, x, y = popupGeometry(97, 22)
	if w != "97" || h != "22" || x != "0" || y != "0" {
		t.Fatalf("clamped geometry = (%s,%s,%s,%s)", w, h, x, y)
	}
}

func TestOpenPopupToggleClose(t *testing.T) {
	r := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{matchPrefix("display-message", "-t", "/dev/ttys001"), ProcResult{Stdout: []byte("code\n")}},
			{matchCmd("list-panes"), ProcResult{Stdout: []byte("%5\t1\n%6\t0\n")}},
			{matchPrefix("kill-pane", "-t", "%5"), ProcResult{ReturnCode: 0}},
		},
	}
	ctx := newTestCtx(t, r.fn, nil)
	if rc := openPopupWithExec(ctx, "/dev/ttys001", defaultExecFunc); rc != 0 {
		t.Fatalf("expected rc=0, got %d", rc)
	}
	foundKill := false
	for _, c := range r.calls {
		if len(c) >= 6 && c[3] == "kill-pane" && c[5] == "%5" {
			foundKill = true
		}
	}
	if !foundKill {
		t.Fatalf("expected kill-pane -t %%5, calls=%v", r.calls)
	}
}

func TestOpenPopupLauncherSkip(t *testing.T) {
	r := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{matchPrefix("display-message", "-t", "/dev/ttys001", "-p", "#{session_name}"), ProcResult{Stdout: []byte("code\n")}},
			{matchCmd("list-panes"), ProcResult{Stdout: []byte("")}},
			{matchPrefix("display-message", "-t", "/dev/ttys001", "-p"), ProcResult{Stdout: []byte("140\t40\t140\t38\t@1\t1\n")}},
		},
	}
	ctx := newTestCtx(t, r.fn, nil)
	if rc := openPopupWithExec(ctx, "/dev/ttys001", defaultExecFunc); rc != 0 {
		t.Fatalf("expected rc=0 on launcher skip, got %d", rc)
	}
	for _, c := range r.calls {
		if len(c) >= 4 && c[3] == "new-pane" {
			t.Fatalf("should not spawn new-pane when @launcher=1: %v", r.calls)
		}
	}
}

func TestOpenPopupNewPaneUsesSelfCommand(t *testing.T) {
	r := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{matchPrefix("display-message", "-t", "/dev/ttys002", "-p", "#{session_name}"), ProcResult{Stdout: []byte("code\n")}},
			{matchCmd("list-panes"), ProcResult{Stdout: []byte("")}},
			{matchPrefix("display-message", "-t", "/dev/ttys002", "-p"), ProcResult{Stdout: []byte("140\t40\t140\t38\t@7\t0\n")}},
			{matchCmd("new-pane"), ProcResult{Stdout: []byte("%9\n")}},
			{matchPrefix("set-option", "-p", "-t", "%9", "@menu_pane", "1"), ProcResult{ReturnCode: 0}},
		},
	}
	ctx := newTestCtx(t, r.fn, map[string]string{
		"CLAUDE_SELECT_TMUX_SOCK": "claude",
	})

	if rc := openPopupWithExec(ctx, "/dev/ttys002", defaultExecFunc); rc != 0 {
		t.Fatalf("expected rc=0, got %d", rc)
	}
	var newPaneCall []string
	var setOptFound bool
	for _, c := range r.calls {
		if len(c) >= 4 && c[3] == "new-pane" {
			newPaneCall = c
		}
		if len(c) >= 9 && c[3] == "set-option" && c[6] == "%9" && c[7] == "@menu_pane" && c[8] == "1" {
			setOptFound = true
		}
	}
	if newPaneCall == nil {
		t.Fatalf("new-pane was not called: %v", r.calls)
	}
	joined := strings.Join(newPaneCall, " ")
	if !strings.Contains(joined, "/opt/bin/claude-select --switch") {
		t.Fatalf("expected self binary --switch in new-pane: %s", joined)
	}
	if !strings.Contains(joined, "CLAUDE_SELECT_SELF=/opt/bin/claude-select") {
		t.Fatalf("expected CLAUDE_SELECT_SELF in -e args: %s", joined)
	}
	if !strings.Contains(joined, "CLAUDE_SELECT_CLIENT=/dev/ttys002") {
		t.Fatalf("expected CLAUDE_SELECT_CLIENT in -e args: %s", joined)
	}
	if !setOptFound {
		t.Fatalf("expected @menu_pane=1 set-option on %%9: %v", r.calls)
	}
}

func TestOpenPopupDisplayPopupFallback(t *testing.T) {
	r := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{matchPrefix("display-message", "-t", "/dev/ttys003", "-p", "#{session_name}"), ProcResult{Stdout: []byte("code\n")}},
			{matchCmd("list-panes"), ProcResult{Stdout: []byte("")}},
			{matchPrefix("display-message", "-t", "/dev/ttys003", "-p"), ProcResult{Stdout: []byte("120\t36\t120\t34\t@2\t0\n")}},
			{matchCmd("new-pane"), ProcResult{ReturnCode: 1}},
			{matchPrefix("display-popup", "-C", "-c", "/dev/ttys003"), ProcResult{ReturnCode: 0}},
		},
	}
	ctx := newTestCtx(t, r.fn, nil)

	var execBin string
	var execArgv []string
	rc := openPopupWithExec(ctx, "/dev/ttys003", func(bin string, argv []string, envv []string) error {
		execBin = bin
		execArgv = argv
		return nil
	})
	if rc != 1 {
		t.Fatalf("expected rc=1 when exec returns, got %d", rc)
	}
	if execBin != "/usr/bin/tmux" {
		t.Fatalf("execBin = %q, want /usr/bin/tmux", execBin)
	}
	joined := strings.Join(execArgv, " ")
	if !strings.Contains(joined, "display-popup -c /dev/ttys003 -E -B") {
		t.Fatalf("unexpected fallback argv: %s", joined)
	}
	if !strings.Contains(joined, "/opt/bin/claude-select --switch") {
		t.Fatalf("display-popup fallback should run the self binary: %s", joined)
	}
}

func TestPlanNameUpdatesAndSyncNames(t *testing.T) {
	projDir := t.TempDir()
	home := t.TempDir()
	claudeDir := filepath.Join(home, ".claude")
	stateDir := filepath.Join(home, "state")

	// Create transcript in encoded project dir.
	encoded := nonAlnumRunRe.ReplaceAllString(projDir, "-")
	pdir := filepath.Join(claudeDir, "projects", encoded)
	if err := os.MkdirAll(pdir, 0o755); err != nil {
		t.Fatal(err)
	}
	sid1 := "11111111-1111-1111-1111-111111111111"
	sid2 := "22222222-2222-2222-2222-222222222222"
	tr1 := filepath.Join(pdir, sid1+".jsonl")
	tr2 := filepath.Join(pdir, sid2+".jsonl")
	if err := os.WriteFile(tr1, []byte(`{"type":"custom-title","customTitle":"Alpha Task"}`+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(tr2, []byte(`{"type":"custom-title","customTitle":"Beta Claimed"}`+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	// Make tr2 newer so claim picks sid2.
	future := time.Now().Add(5 * time.Second)
	_ = os.Chtimes(tr2, future, future)

	resolver := newTitleResolver(claudeDir)
	_, tok1, ok := resolver.gate(sid1)
	if !ok {
		t.Fatal("gate(sid1) failed")
	}

	rows := [][]string{
		// Window 0: already has sid1 with matching tmt -> skipped.
		{"0", sid1, "Alpha Task", projDir, "a0", "a1", "i0", "i1", tok1, ""},
		// Window 1: Claude window without sid whose name contains slug -> claims sid2.
		{"1", "", slugOf(projDir), projDir, "", "", "", "", "", ""},
		// Window 2: Non-Claude tool window with missing @a0..@i1 -> fills halves only, no rename/setsid.
		{"2", "", "codex-proj", projDir, "", "", "", "", "", "direct-codex"},
	}
	updates := planNameUpdates(rows, resolver)

	var sawRename1, sawSetSID1, sawToolHalf, sawWin0 bool
	for _, u := range updates {
		if u[1] == "0" {
			sawWin0 = true
		}
		if u[0] == "rename" && u[1] == "1" && u[2] == "Beta Claimed" {
			sawRename1 = true
		}
		if u[0] == "setsid" && u[1] == "1" && u[2] == sid2 {
			sawSetSID1 = true
		}
		if u[0] == "setopt" && u[1] == "2" && u[2] == "@a0" {
			sawToolHalf = true
		}
		if u[1] == "2" && (u[0] == "rename" || u[0] == "setsid") {
			t.Fatalf("non-Claude tool window should not rename/setsid: %v", u)
		}
	}
	if sawWin0 {
		t.Fatalf("window 0 with unchanged @tmt should be skipped: %v", updates)
	}
	if !sawRename1 || !sawSetSID1 {
		t.Fatalf("expected rename+setsid for window 1, got %v", updates)
	}
	if !sawToolHalf {
		t.Fatalf("expected tab halves populated for tool window 2, got %v", updates)
	}

	// Now exercise syncNames end-to-end with scripted runner and verify recordLaunchMode writes ledger.
	var tableLines []string
	for _, r := range rows {
		tableLines = append(tableLines, strings.Join(r, "\t"))
	}
	runner := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{matchCmd("list-windows"), ProcResult{Stdout: []byte(strings.Join(tableLines, "\n") + "\n")}},
		},
	}
	tm, _ := NewSelectTmux("/usr/bin/tmux", "claude", "", runner.fn)
	ctx := &SelectContext{
		Tmux:      tm,
		ClaudeDir: claudeDir,
		Home:      home,
		StateDir:  stateDir,
		Session:   codeSession,
	}
	applied := syncNames(ctx, resolver)
	if applied != len(updates) {
		t.Fatalf("syncNames applied=%d want %d", applied, len(updates))
	}
	ledgerPath := launchModesFilePath(stateDir)
	if _, err := os.Stat(ledgerPath); err != nil {
		t.Fatalf("expected launch-modes ledger written on setsid: %v", err)
	}
}

func TestOpenNewResumeToolDirect(t *testing.T) {
	workDir := t.TempDir()
	r := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{matchPrefix("list-windows", "-t", "=code:", "-F", "#{window_name}"), ProcResult{Stdout: []byte("")}},
			{matchPrefix("list-windows", "-t", "=code:", "-F", "#{window_id}\t#{@launcher}"), ProcResult{Stdout: []byte("@99\t1\n")}},
			{matchCmd("new-window"), ProcResult{Stdout: []byte("3\n")}},
		},
	}
	ctx := newTestCtx(t, r.fn, nil)

	// openNew
	if !openNew(ctx, workDir) {
		t.Fatal("openNew returned false")
	}
	if openNew(ctx, filepath.Join(workDir, "nonexistent")) {
		t.Fatal("openNew should reject missing dir")
	}

	// openResume
	if !openResume(ctx, "abc-123", workDir) {
		t.Fatal("openResume returned false")
	}
	if openResume(ctx, "../evil", workDir) {
		t.Fatal("openResume should reject bad sid")
	}

	// openTool (new window)
	toolsTxt := fmt.Sprintf("htop | System Monitor | %s | htop\n", workDir)
	if err := os.WriteFile(ctx.ToolsFile, []byte(toolsTxt), 0o644); err != nil {
		t.Fatal(err)
	}
	r.steps = append([]fakeStep{
		{matchPrefix("list-windows", "-t", "=code:", "-F", "#{window_index}\t#{@tool}\t#{@proj}\t#{window_name}"), ProcResult{Stdout: []byte("")}},
	}, r.steps...)
	if !openTool(ctx, "htop") {
		t.Fatal("openTool(htop) returned false")
	}
	if openTool(ctx, "missing") {
		t.Fatal("openTool(missing) should return false")
	}

	// openDirect (codex + claude)
	if !openDirect(ctx, "codex", workDir, "codex-sid-1") {
		t.Fatal("openDirect(codex) returned false")
	}
	if !openDirect(ctx, "claude", workDir, "claude-sid-1") {
		t.Fatal("openDirect(claude) returned false")
	}
	if openDirect(ctx, "unknown", workDir, "") {
		t.Fatal("openDirect(unknown) should return false")
	}

	var sawLauncherKill, sawDirectSID, sawToolScript, sawFinishExit bool
	for _, c := range r.calls {
		s := strings.Join(c, " ")
		if strings.Contains(s, "kill-window -t @99") {
			sawLauncherKill = true
		}
		if strings.Contains(s, "@direct_sid codex-sid-1") {
			sawDirectSID = true
		}
		if strings.Contains(s, toolScript) {
			sawToolScript = true
		}
		if strings.Contains(s, "--finish-window-exit") {
			sawFinishExit = true
		}
	}
	if sawLauncherKill {
		t.Fatal("permanent home launcher @99 must NOT be killed when opening work windows")
	}
	if !sawDirectSID || !sawToolScript || !sawFinishExit {
		t.Fatalf("missing expected calls: directSID=%v toolScript=%v finishExit=%v", sawDirectSID, sawToolScript, sawFinishExit)
	}
}

func TestKillWindowAndCompact(t *testing.T) {
	// Refuse window index 0 unconditionally even if unmarked with @proj set
	r0 := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{matchCmd("list-windows"), ProcResult{Stdout: []byte("0\t@9\twork0\t/tmp\t0\n")}},
			{matchPrefix("kill-window", "-t", "@9"), ProcResult{ReturnCode: 0}},
		},
	}
	ctx0 := newTestCtx(t, r0.fn, nil)
	if killWindow(ctx0, "0") {
		t.Fatal("killWindow should refuse index 0 unconditionally")
	}

	// Refuse @launcher=1 at any index
	r1 := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{matchCmd("list-windows"), ProcResult{Stdout: []byte("2\t@1\tmenu\t\t1\n")}},
		},
	}
	ctx1 := newTestCtx(t, r1.fn, nil)
	if killWindow(ctx1, "2") {
		t.Fatal("killWindow should refuse @launcher=1")
	}

	// Refuse legacy menu window without @proj
	r2 := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{matchCmd("list-windows"), ProcResult{Stdout: []byte("2\t@2\tmenu\t\t\n")}},
		},
	}
	ctx2 := newTestCtx(t, r2.fn, nil)
	if killWindow(ctx2, "2") {
		t.Fatal("killWindow should refuse legacy menu")
	}

	// Killing active last real window selects home window @0 and kills @5 (no new-window spawn)
	r3 := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{matchPrefix("list-windows", "-t", "=code:", "-F", "#{window_index}\t#{window_id}\t#{window_name}\t#{@proj}\t#{@launcher}"),
				ProcResult{Stdout: []byte("0\t@0\tmenu\t\t1\n1\t@5\twork\t/tmp\t0\n")}},
			{matchPrefix("list-windows", "-t", "=code:", "-F", "#{window_index}\t#{window_id}\t#{window_active}\t#{window_last_flag}\t#{@launcher}"),
				ProcResult{Stdout: []byte("0\t@0\t0\t1\t1\n1\t@5\t1\t0\t0\n")}},
			{matchPrefix("select-window", "-t", "@0"), ProcResult{ReturnCode: 0}},
			{matchPrefix("kill-window", "-t", "@5"), ProcResult{ReturnCode: 0}},
			{matchPrefix("list-windows", "-t", "=code:", "-F", "#{window_index}\t#{@launcher}"),
				ProcResult{Stdout: []byte("0\t1\n1\t0\n3\t0\n")}},
			{matchPrefix("show-options", "-A", "-v", "-t", "=code:", "base-index"), ProcResult{Stdout: []byte("0\n")}},
			{matchPrefix("move-window", "-r", "-t", "=code"), ProcResult{ReturnCode: 0}},
			{matchPrefix("wait-for", "-S", "mp_ws_tmux"), ProcResult{ReturnCode: 0}},
		},
	}
	ctx3 := newTestCtx(t, r3.fn, nil)
	if !killWindow(ctx3, "1") {
		t.Fatal("killWindow(1) should succeed")
	}
	var spawnedLauncher, selectedHome, killedWork bool
	for _, c := range r3.calls {
		s := strings.Join(c, " ")
		if strings.Contains(s, "new-window") {
			spawnedLauncher = true
		}
		if strings.Contains(s, "select-window -t @0") {
			selectedHome = true
		}
		if strings.Contains(s, "kill-window -t @5") {
			killedWork = true
		}
	}
	if spawnedLauncher || !selectedHome || !killedWork {
		t.Fatalf("unexpected kill sequence: spawned=%v selectedHome=%v killed=%v", spawnedLauncher, selectedHome, killedWork)
	}

	if !compactWindows(ctx3) {
		t.Fatal("compactWindows should succeed when home 0 is anchored with base-index 0")
	}
	var sawMoveR, sawWaitFor bool
	for _, c := range r3.calls {
		s := strings.Join(c, " ")
		if strings.Contains(s, "move-window -r -t =code") {
			sawMoveR = true
		}
		if strings.Contains(s, "wait-for -S mp_ws_tmux") {
			sawWaitFor = true
		}
	}
	if !sawMoveR || !sawWaitFor {
		t.Fatalf("expected move-window -r and wait-for -S: moveR=%v waitFor=%v", sawMoveR, sawWaitFor)
	}

	// Refuse compacting when base-index is 0 but window 0 is NOT anchored as @launcher=1.
	rBad := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{matchPrefix("list-windows", "-t", "=code:", "-F", "#{window_index}\t#{@launcher}"),
				ProcResult{Stdout: []byte("1\t0\n3\t0\n")}},
			{matchPrefix("show-options", "-A", "-v", "-t", "=code:", "base-index"), ProcResult{Stdout: []byte("0\n")}},
		},
	}
	ctxBad := newTestCtx(t, rBad.fn, nil)
	if compactWindows(ctxBad) {
		t.Fatal("compactWindows should refuse when base-index=0 and home 0 is missing")
	}
}

func TestRealTmuxPermanentWindowZeroLifecycle(t *testing.T) {
	tmuxBin, err := exec.LookPath("tmux")
	if err != nil {
		t.Skip("tmux not installed")
	}
	tmpDir := t.TempDir()
	sockDir, err := os.MkdirTemp("/tmp", "csw0-*")
	if err != nil {
		t.Fatal(err)
	}
	sockPath := filepath.Join(sockDir, "s.sock")
	env := map[string]string{
		"HOME":                      tmpDir,
		"TMUX_TMPDIR":               sockDir,
		"CLAUDE_SELECT_TMUX":        tmuxBin,
		"CLAUDE_SELECT_SOCKET_PATH": sockPath,
	}
	ctx, err := NewSelectContext(env, nil)
	if err != nil {
		t.Fatal(err)
	}
	ctx.SelfArgv = []string{"/bin/sh", "-c", "sleep 300"}
	t.Cleanup(func() {
		ctx.Tmux.OK("kill-server")
		_ = os.RemoveAll(sockDir)
	})

	// Bootstrap fresh session at base-index 0 with anchored permanent home window 0.
	res := ctx.Tmux.runChained(
		[]string{"start-server"},
		[]string{"set-option", "-g", "base-index", "0"},
		[]string{"set-option", "-g", "renumber-windows", "off"},
		[]string{"new-session", "-d", "-s", "code", "-n", "menu", "--", "sleep", "300"},
		[]string{"run-shell", "-C", "-t", "=code:0", homeWindowAnchor},
	)
	if res.ReturnCode != 0 {
		t.Fatalf("bootstrap failed: rc=%d stderr=%s", res.ReturnCode, string(res.Stderr))
	}

	// Empty start has :0 with @launcher=1 and remain-on-exit=on.
	rows := windowTable(ctx, []string{"#{window_index}", "#{@launcher}", "#{remain-on-exit}"})
	if len(rows) != 1 || rows[0][0] != "0" || rows[0][1] != "1" || rows[0][2] != "on" {
		t.Fatalf("unexpected initial home window: %#v", rows)
	}

	// Opening first 4 work windows lands at 1, 2, 3, 4 while keeping 0 alive.
	for want := 1; want <= 4; want++ {
		if !newWorkWindow(ctx, fmt.Sprintf("w%d", want), []string{"sleep", "300"}, tmpDir, "", "", "", false, [2]string{"@proj", tmpDir}) {
			t.Fatalf("failed to create work window %d", want)
		}
	}
	indices := func() []string {
		var out []string
		for _, r := range windowTable(ctx, []string{"#{window_index}"}) {
			out = append(out, r[0])
		}
		return out
	}
	if got := strings.Join(indices(), ","); got != "0,1,2,3,4" {
		t.Fatalf("indices after 4 opens = %q, want 0,1,2,3,4", got)
	}

	// Killing window 0 must be refused.
	if killWindow(ctx, "0") {
		t.Fatal("killWindow(0) must be refused on real tmux")
	}

	// Focus window 1, then window 2 (so MRU last is 1). Kill active window 2 -> stays on MRU work window 1 (NOT 0).
	ctx.Tmux.OK("select-window", "-t", "=code:1")
	ctx.Tmux.OK("select-window", "-t", "=code:2")
	if !killWindow(ctx, "2") {
		t.Fatal("killWindow(2) failed")
	}
	activeIdx, _ := ctx.Tmux.Out("display-message", "-p", "-t", "=code:", "#{window_index}")
	if strings.TrimSpace(activeIdx) != "1" {
		t.Fatalf("active after killing active 2 = %q, want 1", strings.TrimSpace(activeIdx))
	}

	// Reopening after killing 2 must reuse slot 2 (NOT jump to 5!).
	if !newWorkWindow(ctx, "reopened", []string{"sleep", "300"}, tmpDir, "", "", "", false, [2]string{"@proj", tmpDir}) {
		t.Fatal("reopen after killing 2 failed")
	}
	if got := strings.Join(indices(), ","); got != "0,1,2,3,4" {
		t.Fatalf("indices after reopening 2 = %q, want 0,1,2,3,4 (must reuse 2, not 5)", got)
	}

	// Killing background window 4 while 2 is active must keep focus on 2.
	if !killWindow(ctx, "4") {
		t.Fatal("killWindow(4) failed")
	}
	activeIdx, _ = ctx.Tmux.Out("display-message", "-p", "-t", "=code:", "#{window_index}")
	if strings.TrimSpace(activeIdx) != "2" {
		t.Fatalf("active after killing background 4 = %q, want 2", strings.TrimSpace(activeIdx))
	}

	// Compacting 0,1,3 after killing 2 keeps 0 at 0 and compresses work windows to 1,2.
	if !killWindow(ctx, "2") {
		t.Fatal("killWindow(2) failed")
	}
	if !compactWindows(ctx) {
		t.Fatal("compactWindows failed")
	}
	if got := strings.Join(indices(), ","); got != "0,1,2" {
		t.Fatalf("indices after compact = %q, want 0,1,2", got)
	}

	// Killing all remaining work windows lands cleanly on permanent home window 0.
	if !killWindow(ctx, "2") || !killWindow(ctx, "1") {
		t.Fatal("killing remaining work windows failed")
	}
	if got := strings.Join(indices(), ","); got != "0" {
		t.Fatalf("indices after killing last work window = %q, want 0", got)
	}
	activeIdx, _ = ctx.Tmux.Out("display-message", "-p", "-t", "=code:", "#{window_index}")
	if strings.TrimSpace(activeIdx) != "0" {
		t.Fatalf("active after killing last work window = %q, want 0", strings.TrimSpace(activeIdx))
	}
}

func TestRunActionAndRefreshSocketPublish(t *testing.T) {
	r := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{matchPrefix("select-window", "-t", "=code:2"), ProcResult{ReturnCode: 0}},
			{matchPrefix("move-window", "-r", "-t", "=code"), ProcResult{ReturnCode: 0}},
			{matchCmd("detach-client"), ProcResult{ReturnCode: 0}},
		},
	}
	ctx := newTestCtx(t, r.fn, nil)

	if rc := runAction(ctx, []string{"win", "2"}); rc != 0 {
		t.Fatalf("win 2 rc=%d", rc)
	}
	if rc := runAction(ctx, []string{"win", "bad"}); rc != 1 {
		t.Fatalf("win bad rc=%d, want 1", rc)
	}
	if rc := runAction(ctx, []string{"compact"}); rc != 0 {
		t.Fatalf("compact rc=%d", rc)
	}
	if rc := runAction(ctx, []string{"detach"}); rc != 0 {
		t.Fatalf("detach rc=%d", rc)
	}
	if rc := runAction(ctx, []string{"bogus"}); rc != 2 {
		t.Fatalf("bogus rc=%d, want 2", rc)
	}
	ops := newDefaultBackendOps(ctx, nil)
	if !ops.PublishSocket("/tmp/cs.1/f.sock") {
		t.Fatal("publishRefreshSocket returned false")
	}
	if !ops.UnpublishSocket() {
		t.Fatal("unpublishRefreshSocket returned false")
	}
}

func TestSignPanelRequestAndWebPanelHTTP(t *testing.T) {
	key := []byte("0123456789abcdef0123456789abcdef")
	ts := "1700000000"
	body := []byte(`{"action":"toggle","client_pid":4242}`)

	mac := hmac.New(sha256.New, key)
	mac.Write([]byte(ts + "\n" + string(body)))
	wantSig := hex.EncodeToString(mac.Sum(nil))
	if got := signPanelRequest(key, ts, body); got != wantSig {
		t.Fatalf("signPanelRequest = %s, want %s", got, wantSig)
	}

	// Real ephemeral httptest.Server on 127.0.0.1.
	var receivedBody []byte
	var receivedTS, receivedSig string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		if req.URL.Path != panelPath {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		receivedTS = req.Header.Get(panelTSHeader)
		receivedSig = req.Header.Get(panelSigHeader)
		receivedBody, _ = io.ReadAll(req.Body)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"ok":true,"delivered":1}`))
	}))
	defer srv.Close()

	keyFile := filepath.Join(t.TempDir(), "panel.key")
	if err := os.WriteFile(keyFile, append(key, '\n'), 0o600); err != nil {
		t.Fatal(err)
	}

	line := strings.Join([]string{
		"/dev/ttys010",
		"/dev/ttys010 4242",
		"/dev/ttys010 4242",
		"",
		srv.URL,
		keyFile,
	}, unitSep)
	r := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{matchCmd("list-clients"), ProcResult{Stdout: []byte(line + "\n")}},
		},
	}
	ctx := newTestCtx(t, r.fn, nil)

	if role := clientWebRole(ctx, "/dev/ttys010"); role != "web-main" {
		t.Fatalf("clientWebRole = %q, want web-main", role)
	}
	if !webPanel(ctx, "toggle", "/dev/ttys010", nil, func() int64 { return 1700000000 }) {
		t.Fatal("webPanel returned false for valid loopback server")
	}
	if receivedTS != ts || receivedSig != wantSig || !bytes.Equal(receivedBody, body) {
		t.Fatalf("server saw ts=%q sig=%q body=%q", receivedTS, receivedSig, string(receivedBody))
	}
	if webPanel(ctx, "invalid", "/dev/ttys010", nil, nil) {
		t.Fatal("webPanel should reject invalid action")
	}
}

func TestToggleShellShellBackOpenShell(t *testing.T) {
	// Normal terminal: code -> shell (creates shell session) -> shellBack -> code.
	r := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{matchPrefix("display-message", "-t", "/dev/ttys020", "-p", "#{session_name}"), ProcResult{Stdout: []byte("code\n")}},
			{matchCmd("list-clients"), ProcResult{Stdout: []byte("")}},
			{matchCmd("list-panes"), ProcResult{Stdout: []byte("")}},
			{matchPrefix("has-session", "-t", "=shell"), ProcResult{ReturnCode: 1}},
			{matchPrefix("show-options", "-gqv"), ProcResult{Stdout: []byte("")}},
		},
	}
	ctx := newTestCtx(t, r.fn, map[string]string{
		"SHELL":                    "/bin/sh",
		"CLAUDE_SELECT_TEST_SHELL": "1",
	})
	if rc := toggleShell(ctx, "/dev/ttys020", ""); rc != 0 {
		t.Fatalf("toggleShell code->shell rc=%d", rc)
	}
	var createdShell, switchedToShell bool
	for _, c := range r.calls {
		s := strings.Join(c, " ")
		if strings.Contains(s, "new-session -d -s shell") {
			createdShell = true
		}
		if strings.Contains(s, "switch-client -c /dev/ttys020 -t =shell") {
			switchedToShell = true
		}
	}
	if !createdShell || !switchedToShell {
		t.Fatalf("expected shell creation and switch: created=%v switched=%v", createdShell, switchedToShell)
	}

	// shellBack when on shell returns to code.
	rBack := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{matchCmd("list-clients"), ProcResult{Stdout: []byte("")}},
			{matchPrefix("display-message", "-t", "/dev/ttys020", "-p", "#{session_name}"), ProcResult{Stdout: []byte("shell\n")}},
			{matchCmd("list-panes"), ProcResult{Stdout: []byte("")}},
		},
	}
	ctxBack := newTestCtx(t, rBack.fn, nil)
	if rc := shellBack(ctxBack, "/dev/ttys020", ""); rc != 0 {
		t.Fatalf("shellBack rc=%d", rc)
	}
	switchedCode := false
	for _, c := range rBack.calls {
		if strings.Contains(strings.Join(c, " "), "switch-client -c /dev/ttys020 -t =code") {
			switchedCode = true
		}
	}
	if !switchedCode {
		t.Fatalf("expected switch-client to =code: %v", rBack.calls)
	}

	// openShell on web-split is a no-op returning 0.
	splitLine := strings.Join([]string{"/dev/ttys021", "/dev/ttys021 99", "", "/dev/ttys021 99", "", ""}, unitSep)
	rSplit := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{matchCmd("list-clients"), ProcResult{Stdout: []byte(splitLine + "\n")}},
		},
	}
	ctxSplit := newTestCtx(t, rSplit.fn, nil)
	if rc := openShell(ctxSplit, "/dev/ttys021"); rc != 0 {
		t.Fatalf("openShell(web-split) rc=%d, want 0", rc)
	}
	if len(rSplit.calls) != 1 {
		t.Fatalf("web-split openShell should not spawn/switch: %v", rSplit.calls)
	}
}

func TestRefreshSocketServer(t *testing.T) {
	// Use a short base dir under /tmp so the Unix socket path stays below macOS's 104-byte sun_path limit.
	base, err := os.MkdirTemp("/tmp", "cs-test-")
	if err != nil {
		t.Fatalf("MkdirTemp: %v", err)
	}
	t.Cleanup(func() { _ = os.RemoveAll(base) })
	var triggered atomic.Int32
	srv := NewRefreshSocketServer(func() {
		triggered.Add(1)
	}, base)

	sockPath, err := srv.Start()
	if err != nil {
		t.Fatalf("Start failed: %v", err)
	}
	sockDir := filepath.Dir(sockPath)

	// Verify 0700 dir and 0600 socket permissions.
	dirInfo, err := os.Stat(sockDir)
	if err != nil {
		t.Fatalf("stat dir: %v", err)
	}
	if perm := dirInfo.Mode().Perm(); perm != 0o700 {
		t.Fatalf("sockDir perm = %o, want 0700", perm)
	}
	sockInfo, err := os.Stat(sockPath)
	if err != nil {
		t.Fatalf("stat sock: %v", err)
	}
	if perm := sockInfo.Mode().Perm(); perm != 0o600 {
		t.Fatalf("sockPath perm = %o, want 0600", perm)
	}

	client := &http.Client{
		Transport: &http.Transport{
			DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
				var d net.Dialer
				return d.DialContext(ctx, "unix", sockPath)
			},
		},
		Timeout: 2 * time.Second,
	}

	// GET returns JSON status without triggering callback.
	resp, err := client.Get("http://localhost/")
	if err != nil {
		t.Fatalf("GET failed: %v", err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != 200 {
		t.Fatalf("GET status = %d", resp.StatusCode)
	}
	var payload map[string]any
	if err := json.Unmarshal(body, &payload); err != nil {
		t.Fatalf("GET invalid JSON %q: %v", string(body), err)
	}
	if payload["ok"] != true || payload["ui"] != "go" {
		t.Fatalf("GET payload = %v", payload)
	}
	if triggered.Load() != 0 {
		t.Fatalf("GET should not trigger callback, count=%d", triggered.Load())
	}

	// POST triggers callback and returns "ok\n".
	resp2, err := client.Post("http://localhost/", "text/plain", strings.NewReader("trigger(f12)"))
	if err != nil {
		t.Fatalf("POST failed: %v", err)
	}
	body2, _ := io.ReadAll(resp2.Body)
	resp2.Body.Close()
	if resp2.StatusCode != 200 || string(body2) != "ok\n" {
		t.Fatalf("POST status=%d body=%q", resp2.StatusCode, string(body2))
	}
	if triggered.Load() != 1 {
		t.Fatalf("POST trigger count = %d, want 1", triggered.Load())
	}

	// Stop is idempotent and cleans up sockDir.
	srv.Stop()
	srv.Stop()
	if _, err := os.Stat(sockDir); !os.IsNotExist(err) {
		t.Fatalf("expected sockDir removed after Stop, err=%v", err)
	}
}

func TestOpenPopupFastPathSingleIPC(t *testing.T) {
	// 1. CS_POPUP_CTX + CS_POPUP_NO_MENU=1 spawns floating pane + tags @menu_pane in ONE tmux call.
	r := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{matchCmd("new-pane"), ProcResult{Stdout: []byte("%42\n")}},
		},
	}
	ctx := newTestCtx(t, r.fn, map[string]string{
		"CS_POPUP_CTX":     "code|140|40|140|38|@7|",
		"CS_POPUP_NO_MENU": "1",
	})
	if rc := openPopupWithExec(ctx, "/dev/ttys003", nil); rc != 0 {
		t.Fatalf("fast-path openPopup rc=%d, want 0", rc)
	}
	if len(r.calls) != 1 {
		t.Fatalf("expected exactly 1 tmux IPC call, got %d: %v", len(r.calls), r.calls)
	}
	joined := strings.Join(r.calls[0], " ")
	if !strings.Contains(joined, "new-pane -t @7 -O -C -A -B none") ||
		!strings.Contains(joined, " ; set-option -p @menu_pane 1") {
		t.Fatalf("unexpected chained tmux command: %s", joined)
	}

	// 2. CS_POPUP_CTX + CS_POPUP_NO_MENU=0 still checks list-panes and closes an existing menu pane.
	rClose := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{matchCmd("list-panes"), ProcResult{Stdout: []byte("%42\t1\n")}},
			{matchCmd("kill-pane"), ProcResult{}},
		},
	}
	ctxClose := newTestCtx(t, rClose.fn, map[string]string{
		"CS_POPUP_CTX":     "code|140|40|140|38|@7|",
		"CS_POPUP_NO_MENU": "0",
	})
	if rc := openPopupWithExec(ctxClose, "/dev/ttys003", nil); rc != 0 {
		t.Fatalf("close-existing openPopup rc=%d, want 0", rc)
	}
	if len(rClose.calls) != 2 || !strings.Contains(strings.Join(rClose.calls[1], " "), "kill-pane -t %42") {
		t.Fatalf("expected list-panes + kill-pane %%42, got %v", rClose.calls)
	}

	// 3. CS_POPUP_CTX with launcher=1 refuses popup with zero tmux calls.
	rLauncher := &scriptedRunner{t: t}
	ctxLauncher := newTestCtx(t, rLauncher.fn, map[string]string{
		"CS_POPUP_CTX":     "code|140|40|140|38|@1|1",
		"CS_POPUP_NO_MENU": "1",
	})
	if rc := openPopupWithExec(ctxLauncher, "/dev/ttys003", nil); rc != 0 {
		t.Fatalf("launcher fast-path openPopup rc=%d, want 0", rc)
	}
	if len(rLauncher.calls) != 0 {
		t.Fatalf("expected 0 tmux calls on launcher window, got %v", rLauncher.calls)
	}
}

func TestDispatchFullCLISubcommands(t *testing.T) {
	tmp := t.TempDir()
	env := map[string]string{
		"HOME":                     tmp,
		"CLAUDE_CONFIG_DIR":        filepath.Join(tmp, "claude"),
		"MPCLAUDE_STATE_DIR":       filepath.Join(tmp, "state"),
		"CLAUDE_SELECT_TMUX_SOCK":  "test-dispatch",
		"CLAUDE_SELECT_TOOLS_FILE": filepath.Join(tmp, "tools.txt"),
	}
	noopRunner := func(argv []string) ProcResult {
		return ProcResult{ReturnCode: 0}
	}

	if rc := Dispatch([]string{"--help"}, env, noopRunner); rc != 0 {
		t.Fatalf("--help rc=%d", rc)
	}
	if rc := Dispatch([]string{"--version"}, env, noopRunner); rc != 0 {
		t.Fatalf("--version rc=%d", rc)
	}
	if rc := Dispatch([]string{"--data", "bogus"}, env, noopRunner); rc != 2 {
		t.Fatalf("--data bogus rc=%d, want 2", rc)
	}
	if rc := Dispatch([]string{"--data", "recent"}, env, noopRunner); rc != 0 {
		t.Fatalf("--data recent rc=%d, want 0", rc)
	}
	if rc := Dispatch([]string{"--data", "tools"}, env, noopRunner); rc != 0 {
		t.Fatalf("--data tools rc=%d, want 0", rc)
	}
	if rc := Dispatch([]string{"--list", tmp}, env, noopRunner); rc != 0 {
		t.Fatalf("--list rc=%d, want 0", rc)
	}
	if rc := Dispatch([]string{"--sessions", tmp}, env, noopRunner); rc != 0 {
		t.Fatalf("--sessions rc=%d, want 0", rc)
	}
	if rc := Dispatch([]string{"--sync"}, env, noopRunner); rc != 0 {
		t.Fatalf("--sync rc=%d, want 0", rc)
	}
	if rc := Dispatch([]string{"--close-popup"}, env, noopRunner); rc != 0 {
		t.Fatalf("--close-popup rc=%d, want 0", rc)
	}
	if rc := Dispatch([]string{"--toggle-shell", "-bad"}, env, noopRunner); rc != 1 {
		t.Fatalf("--toggle-shell -bad rc=%d, want 1", rc)
	}
	if rc := Dispatch([]string{"--shell-exited"}, env, noopRunner); rc != 0 {
		t.Fatalf("--shell-exited rc=%d, want 0", rc)
	}
	if rc := Dispatch([]string{"--action", "bogus"}, env, noopRunner); rc != 2 {
		t.Fatalf("--action bogus rc=%d, want 2", rc)
	}
	badEnv := copyEnvMap(env)
	badEnv["CLAUDE_SELECT_TMUX_SOCK"] = "bad/name"
	if rc := Dispatch([]string{"--list"}, badEnv, noopRunner); rc != 2 {
		t.Fatalf("bad sock rc=%d, want 2", rc)
	}
}
