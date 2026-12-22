// State-machine and interaction unit tests for the native workbench controller.
package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func makeTestWorkbench(t *testing.T, mode string) (*Workbench, *[]string) {
	t.Helper()
	root := t.TempDir()
	projA := filepath.Join(root, "alpha")
	projB := filepath.Join(root, "beta")
	subA := filepath.Join(projA, "nested")
	if err := os.MkdirAll(subA, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(projB, 0o755); err != nil {
		t.Fatal(err)
	}

	var calls []string
	ops := &BackendOps{
		ListWindows: func(bool) ([]WindowInfo, map[string]OpenWindowTag) {
			return []WindowInfo{
				{Index: "1", Name: "alpha", Proj: projA, SID: "sid-1", Title: "Alpha Work", Active: true},
				{Index: "3", Name: "beta", Proj: projB, SID: "sid-3", Title: "Beta Alert", Bell: true},
			}, nil
		},
		ListRecent: func() []ProjectInfo {
			return []ProjectInfo{
				{CWD: projA, Meta: "5m ago", NewestSID: "sid-1", Clients: []string{"claude-gw"}},
				{CWD: projB, Meta: "1h ago", NewestSID: "sid-3", Clients: []string{"claude-gw", "codex"}},
			}
		},
		ListTools: func() []ToolInfo {
			return append([]ToolInfo{
				{Name: "btop", Label: "System Monitor", Dir: root, Cmd: "btop"},
			}, directToolEntries()...)
		},
		ListSessions: func(dir string, _ map[string]OpenWindowTag) []SessionInfo {
			return []SessionInfo{
				{Action: "WIN", SID: "sid-1", Dir: dir, WinIndex: "1", Title: "Open Session", Meta: "1m ago", IsOpen: true, Provider: "claude", Mode: "claude-gw"},
				{Action: "RESUMEID", SID: "sid-old", Dir: dir, Title: "History Session", Meta: "2h ago", IsOpen: false, Provider: "claude", Mode: "claude-gw"},
			}
		},
		ListDirectSessions: func(dir string) []DirectSessionInfo {
			return []DirectSessionInfo{
				{Agent: "agy", SID: "agy-1", Title: "AGY Thread", CWD: dir, UpdatedAt: 100, Meta: "3m ago", IsCWDMatch: true},
			}
		},
		ListDirs: func(bdir string, expanded map[string]bool) (string, []DirEntryInfo, string) {
			return scanDirectories(bdir, root, expanded, 4)
		},
		SaveBrowseDir: func(dir string) { calls = append(calls, "save:"+dir) },
		Action: func(args ...string) (bool, string) {
			calls = append(calls, strings.Join(args, ":"))
			return true, ""
		},
		Mkdir: mkdirOne,
		Rmdir: rmdirOne,
	}

	wb := newWorkbench(mode, root, "", root, ops)
	wb.setSize(120, 36)
	resolved, entries, errStr := ops.ListDirs(wb.state.BrowseDir, wb.state.ExpandedDirs)
	snap := fetchSnapshotParallel(ops, "", false)
	wb.handleMsg(uiMsg{kind: msgSnapshot, gen: wb.refreshGen, snap: snap, dirResolved: resolved, dirEntries: entries, dirErr: errStr})
	wb.lastRender = renderFrame(wb.state, wb.width, wb.height)
	return wb, &calls
}

func drainMessages(wb *Workbench, wait time.Duration) {
	deadline := time.Now().Add(wait)
	for time.Now().Before(deadline) {
		select {
		case m := <-wb.msgCh:
			wb.handleMsg(m)
		default:
			time.Sleep(2 * time.Millisecond)
		}
	}
}

func TestWorkbenchNavigationFilterAndUnwind(t *testing.T) {
	wb, _ := makeTestWorkbench(t, "once")

	if wb.state.FocusedArea != "running" {
		t.Fatalf("expected initial focus on running, got %q", wb.state.FocusedArea)
	}
	if !hasWindowIndexGap(wb.state.Windows) {
		t.Fatalf("expected index gap for windows [1, 3]")
	}

	// Tab cycles running -> tools -> recent -> dirs -> running in wide mode.
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyTab})
	if wb.state.FocusedArea != "tools" {
		t.Fatalf("after Tab expected tools, got %q", wb.state.FocusedArea)
	}
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyTab})
	if wb.state.FocusedArea != "recent" {
		t.Fatalf("after 2nd Tab expected recent, got %q", wb.state.FocusedArea)
	}
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyShiftTab})
	if wb.state.FocusedArea != "tools" {
		t.Fatalf("after Shift+Tab expected tools, got %q", wb.state.FocusedArea)
	}

	// Filter with '/' and type "beta".
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyRune, Rune: '/'})
	if wb.state.FocusedArea != "filter" {
		t.Fatalf("expected filter focus, got %q", wb.state.FocusedArea)
	}
	for _, r := range "beta" {
		wb.handleKey(TermEvent{Kind: EvKey, Key: KeyRune, Rune: r})
	}
	if len(wb.state.Lists["running"].Rows) != 1 || wb.state.Lists["running"].Rows[0].Win.Index != "3" {
		t.Fatalf("expected running filter to leave only win 3, got %+v", wb.state.Lists["running"].Rows)
	}

	// Esc 1: clears filter and returns to list (does not exit).
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyEsc})
	if wb.state.FilterQuery != "" || wb.state.FocusedArea == "filter" || wb.exiting {
		t.Fatalf("Esc 1 should clear filter without exiting: query=%q focus=%q exiting=%v",
			wb.state.FilterQuery, wb.state.FocusedArea, wb.exiting)
	}

	// Open sessions subview on recent project.
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyRune, Rune: '2'})
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyEnter})
	drainMessages(wb, 30*time.Millisecond)
	if !wb.state.SessionsOpen || len(wb.state.Sessions) != 2 {
		t.Fatalf("expected sessions subview open with 2 sessions, open=%v count=%d",
			wb.state.SessionsOpen, len(wb.state.Sessions))
	}

	// Esc 2: closes sessions subview (does not exit).
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyEsc})
	if wb.state.SessionsOpen || wb.exiting {
		t.Fatalf("Esc 2 should close sessions subview without exiting")
	}

	// Esc 3: exits in once mode.
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyEsc})
	if !wb.exiting || wb.exitCode != 0 {
		t.Fatalf("Esc 3 in once mode should exit(0), got exiting=%v rc=%d", wb.exiting, wb.exitCode)
	}
}

func TestWorkbenchClickAndDoubleClickSemantics(t *testing.T) {
	wb, calls := makeTestWorkbench(t, "once")
	wb.lastRender = renderFrame(wb.state, wb.width, wb.height)

	// Find the second running row hit rect.
	var secondRow HitRect
	found := false
	for _, h := range wb.lastRender.Hits {
		if h.Kind == HitListRow && h.Section == "running" && h.RowIdx == 1 {
			secondRow = h
			found = true
			break
		}
	}
	if !found {
		t.Fatalf("did not find HitListRow for running row 1")
	}

	// First click on non-highlighted row: selects only, does NOT activate.
	wb.handleMouse(TermEvent{Kind: EvMouse, Mouse: MousePress, X: secondRow.X0 + 1, Y: secondRow.Y0})
	drainMessages(wb, 20*time.Millisecond)
	if wb.state.Lists["running"].Index != 1 {
		t.Fatalf("expected index 1 after first click, got %d", wb.state.Lists["running"].Index)
	}
	if len(*calls) != 0 {
		t.Fatalf("first click should not activate, calls=%v", *calls)
	}

	// Second click on now-focused highlighted row: activates win 3 and exits in once mode.
	wb.handleMouse(TermEvent{Kind: EvMouse, Mouse: MousePress, X: secondRow.X0 + 1, Y: secondRow.Y0})
	drainMessages(wb, 30*time.Millisecond)
	if len(*calls) != 1 || (*calls)[0] != "win:3" {
		t.Fatalf("expected win:3 activation on second click, calls=%v", *calls)
	}
	if !wb.exiting {
		t.Fatalf("expected once mode to exit after action")
	}
}

func TestWorkbenchModalsAndDirTree(t *testing.T) {
	wb, calls := makeTestWorkbench(t, "loop")

	// Confirm kill defaults to Cancel; 'n' cancels, 'y' confirms.
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyRune, Rune: 'x'})
	if wb.state.Modal != ModalConfirm || wb.state.Confirm.FocusIdx != 0 {
		t.Fatalf("expected confirm modal with Cancel focus, got modal=%v focus=%d",
			wb.state.Modal, wb.state.Confirm.FocusIdx)
	}
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyRune, Rune: 'n'})
	if wb.state.Modal != ModalNone {
		t.Fatalf("expected confirm modal dismissed on n")
	}
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyRune, Rune: 'x'})
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyRune, Rune: 'y'})
	drainMessages(wb, 30*time.Millisecond)
	if len(*calls) == 0 || (*calls)[0] != "killwin:1" {
		t.Fatalf("expected kill:1, got %v", *calls)
	}

	// Mkdir modal validates invalid name and creates valid directory.
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyRune, Rune: 'm'})
	if wb.state.Modal != ModalMkdir {
		t.Fatalf("expected mkdir modal")
	}
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyEnter})
	if wb.state.Modal != ModalMkdir || wb.state.Mkdir.Error == "" {
		t.Fatalf("empty dirname should keep mkdir modal open with error")
	}
	for _, r := range "gamma" {
		wb.handleKey(TermEvent{Kind: EvKey, Key: KeyRune, Rune: r})
	}
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyEnter})
	drainMessages(wb, 30*time.Millisecond)
	if wb.state.Modal != ModalNone || !isDir(filepath.Join(wb.state.BrowseDir, "gamma")) {
		t.Fatalf("expected gamma directory to be created")
	}

	// Directory inline expand with Right / collapse with Left.
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyRune, Rune: '3'})
	// Move to "alpha" (which has child "nested").
	for i, row := range wb.state.Lists["dirs"].Rows {
		if row.Dir != nil && row.Dir.Name == "alpha" {
			wb.state.Lists["dirs"].Index = i
			break
		}
	}
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyRight})
	drainMessages(wb, 30*time.Millisecond)
	foundNested := false
	for _, row := range wb.state.Lists["dirs"].Rows {
		if row.Dir != nil && row.Dir.Name == "nested" && row.Dir.Depth == 1 {
			foundNested = true
		}
	}
	if !foundNested {
		t.Fatalf("expected Right arrow to expand alpha and show nested child")
	}
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyLeft})
	drainMessages(wb, 30*time.Millisecond)
	for _, row := range wb.state.Lists["dirs"].Rows {
		if row.Dir != nil && row.Dir.Name == "nested" {
			t.Fatalf("expected Left arrow to collapse alpha")
		}
	}

	// Direct modal hotkey '3' launches AGY directly.
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyRune, Rune: 'd'})
	drainMessages(wb, 30*time.Millisecond)
	if wb.state.Modal != ModalDirect || len(wb.state.Direct.List.Rows) != 1 {
		t.Fatalf("expected DirectModal open with 1 history session")
	}
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyRune, Rune: '3'})
	drainMessages(wb, 30*time.Millisecond)
	if wb.state.Modal != ModalNone {
		t.Fatalf("expected DirectModal closed after hotkey 3")
	}
	foundDirect := false
	for _, c := range *calls {
		if len(c) >= 11 && c[:11] == "direct:agy:" {
			foundDirect = true
		}
	}
	if !foundDirect {
		t.Fatalf("expected direct:agy call, got %v", *calls)
	}

	// Ctrl+Q is swallowed in loop mode.
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyCtrlQ})
	if wb.exiting {
		t.Fatalf("Ctrl+Q must never exit persistent menu")
	}
}

func TestAsyncDirScanDropsStaleGeneration(t *testing.T) {
	root := t.TempDir()
	dirA := filepath.Join(root, "dirA")
	dirB := filepath.Join(root, "dirB")
	if err := os.MkdirAll(filepath.Join(dirA, "fromA"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(dirB, "fromB"), 0o755); err != nil {
		t.Fatal(err)
	}

	releaseA := make(chan struct{})
	startedA := make(chan struct{})
	ops := &BackendOps{
		ListWindows: func(bool) ([]WindowInfo, map[string]OpenWindowTag) { return nil, nil },
		ListRecent:  func() []ProjectInfo { return nil },
		ListTools:   func() []ToolInfo { return nil },
		ListDirs: func(bdir string, expanded map[string]bool) (string, []DirEntryInfo, string) {
			if bdir == dirA {
				close(startedA)
				<-releaseA
			}
			return scanDirectories(bdir, root, expanded, 4)
		},
	}

	wb := newWorkbench("loop", root, "", root, ops)
	wb.setSize(120, 36)

	// Start slow enter into dirA, then immediately supersede with dirB.
	wb.enterDirectory(dirA, "")
	<-startedA
	wb.enterDirectory(dirB, "")
	drainMessages(wb, 30*time.Millisecond)

	if wb.state.BrowseDir != dirB {
		t.Fatalf("expected BrowseDir=%q after entering dirB, got %q", dirB, wb.state.BrowseDir)
	}

	// Release stale dirA scan and verify it is dropped by dirGen fence.
	close(releaseA)
	drainMessages(wb, 30*time.Millisecond)

	if wb.state.BrowseDir != dirB {
		t.Fatalf("stale dirA scan overwrote BrowseDir: got %q, want %q", wb.state.BrowseDir, dirB)
	}
	foundB := false
	for _, row := range wb.state.Lists["dirs"].Rows {
		if row.Dir != nil && row.Dir.Name == "fromA" {
			t.Fatalf("stale dirA entry leaked into dirs list")
		}
		if row.Dir != nil && row.Dir.Name == "fromB" {
			foundB = true
		}
	}
	if !foundB {
		t.Fatalf("expected fromB entry to remain in dirs list")
	}
}

func TestFetchSnapshotParallelCoalescesWindowQueryWhenSessionsOpen(t *testing.T) {
	projDir := t.TempDir()
	sidOpen := "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
	storeDir := filepath.Join(projDir, ".claude", "projects", mangleProjectPath(projDir))
	if err := os.MkdirAll(storeDir, 0o755); err != nil {
		t.Fatal(err)
	}
	content := `{"type":"user","cwd":` + jsonQuote(projDir) + `,"message":{"role":"user","content":"hello"}}` + "\n" +
		`{"type":"custom-title","customTitle":"Coalesced Session"}` + "\n"
	if err := os.WriteFile(filepath.Join(storeDir, sidOpen+".jsonl"), []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}

	var listWinCalls int
	r := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{
				match: matchPrefix("list-windows", "-t", "=code:"),
				res: ProcResult{
					Stdout: []byte("1\talpha\t" + projDir + "\t" + sidOpen + "\t0\t1\t0\t\t\n2\tmenu\t\t\t0\t0\t1\t\t\n"),
				},
			},
		},
	}
	countingRunner := func(argv []string) ProcResult {
		for _, a := range argv {
			if a == "list-windows" {
				listWinCalls++
				break
			}
		}
		return r.fn(argv)
	}
	ctx := newTestCtx(t, countingRunner, nil)
	ctx.ClaudeDir = filepath.Join(projDir, ".claude")
	ops := newDefaultBackendOps(ctx, newTitleResolver(ctx.ClaudeDir))

	snap := fetchSnapshotParallel(ops, projDir, true)
	if listWinCalls != 1 {
		t.Fatalf("expected 1 coalesced list-windows call when sessions open, got %d", listWinCalls)
	}
	if len(snap.Windows) != 1 || snap.Windows[0].Index != "1" {
		t.Fatalf("expected launcher excluded and 1 work window, got %+v", snap.Windows)
	}
	foundOpen := false
	for _, s := range snap.Sessions {
		if s.SID == sidOpen && s.IsOpen && s.WinIndex == "1" {
			foundOpen = true
		}
	}
	if !foundOpen {
		t.Fatalf("expected open session %s matched to window 1 from coalesced snapshot, got %+v", sidOpen, snap.Sessions)
	}
}

func TestNarrowDeferredProjectionAndFocusReducer(t *testing.T) {
	wb, _ := makeTestWorkbench(t, "once")
	wb.setSize(72, 24) // narrow mode, active tab = running

	// Filter while on running tab; hidden tabs are marked dirty rather than projected eagerly.
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyRune, Rune: '/'})
	for _, r := range "beta" {
		wb.handleKey(TermEvent{Kind: EvKey, Key: KeyRune, Rune: r})
	}
	if !wb.dirtySections["recent"] || !wb.dirtySections["dirs"] || !wb.dirtySections["tools"] {
		t.Fatalf("expected hidden narrow sections marked dirty while filtering, got %+v", wb.dirtySections)
	}
	if wb.dirtySections["running"] {
		t.Fatalf("visible running section must not remain dirty")
	}

	// Switching to recent tab via Enter (leave filter) + Tab projects recent on demand.
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyEnter})
	if wb.state.FocusedArea != "running" {
		t.Fatalf("expected filter return to running in narrow mode, got %q", wb.state.FocusedArea)
	}
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyTab})
	if wb.state.ActiveTab != "recent" || wb.state.FocusedArea != "recent" {
		t.Fatalf("expected Tab in narrow mode to move to recent, got tab=%q focus=%q", wb.state.ActiveTab, wb.state.FocusedArea)
	}
	if wb.dirtySections["recent"] {
		t.Fatalf("recent section should be projected once focused")
	}
	if len(wb.state.Lists["recent"].Rows) != 1 || wb.state.Lists["recent"].Rows[0].Project == nil || filepath.Base(wb.state.Lists["recent"].Rows[0].Project.CWD) != "beta" {
		t.Fatalf("expected filtered recent row for beta, got %+v", wb.state.Lists["recent"].Rows)
	}
}

func TestDirectPickerDescriptorParityAcrossRenderKeyAndClick(t *testing.T) {
	wb, calls := makeTestWorkbench(t, "loop")
	wb.openDirectModal(wb.state.BrowseDir, "sid-resume-42")
	wb.lastRender = renderFrame(wb.state, wb.width, wb.height)

	// Clicking direct-0 must pass dynamic ResumeSID to OpenDirect("claude", dir, "sid-resume-42").
	var hit0 HitRect
	found := false
	for _, h := range wb.lastRender.Hits {
		if h.Kind == HitModalButton && h.ID == "direct-0" {
			hit0 = h
			found = true
			break
		}
	}
	if !found {
		t.Fatalf("missing direct-0 hit")
	}
	wb.handleMouse(TermEvent{Kind: EvMouse, Mouse: MousePress, X: hit0.X0 + 1, Y: hit0.Y0})
	drainMessages(wb, 30*time.Millisecond)
	want := "direct:claude:" + wb.state.BrowseDir + ":sid-resume-42"
	if len(*calls) == 0 || (*calls)[len(*calls)-1] != want {
		t.Fatalf("expected %q, got %v", want, *calls)
	}
}

func TestWindowModeScanSharesKnownEmptyAndRecordsLauncherTags(t *testing.T) {
	calls := 0
	var output string
	ctx := newTestCtx(t, func(argv []string) ProcResult {
		if len(argv) < 4 || argv[3] != "list-windows" {
			t.Fatalf("unexpected tmux command %q", argv)
		}
		calls++
		return ProcResult{Stdout: []byte(output)}
	}, nil)
	ops := newDefaultBackendOps(ctx, newTitleResolver(ctx.ClaudeDir))
	windows, modes := ops.ListWindows(true)
	if len(windows) != 0 || modes == nil || len(modes) != 0 {
		t.Fatalf("empty scan must return known-empty modes: %v %v", windows, modes)
	}
	ops.ListSessions(ctx.Home, modes)
	if calls != 1 {
		t.Fatalf("known-empty mode lookup must avoid a second query: %d", calls)
	}
	ops.ListSessions(ctx.Home, nil)
	if calls != 2 {
		t.Fatalf("unknown mode lookup must query tmux: %d", calls)
	}
	output = "2\tmenu\t\tclaude-sid\t0\t1\t1\tdirect-claude\tdirect-sid\n"
	windows, modes = ops.ListWindows(true)
	want := OpenWindowTag{Index: "2", Mode: "claude-direct"}
	if len(windows) != 0 || modes["claude-sid"] != want || modes["direct-sid"] != want {
		t.Fatalf("launcher is hidden but both SID tags must be recorded: %v %v", windows, modes)
	}
}

func TestDirectEmptyHistorySkipsFocusAndRejectsStaleResults(t *testing.T) {
	wb, _ := makeTestWorkbench(t, "loop")
	wb.ops.ListDirectSessions = nil
	wb.openDirectModal(wb.state.BrowseDir, "")
	staleGen := wb.directGen
	wb.openDirectModal(wb.state.BrowseDir, "")
	wb.handleMsg(uiMsg{kind: msgDirectSessions, gen: staleGen, directSess: []DirectSessionInfo{{Agent: "agy", SID: "old"}}})
	if len(wb.state.Direct.List.Rows) != 0 {
		t.Fatal("stale Direct history populated a new picker")
	}
	wb.state.Direct.FocusIdx = 4
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyTab})
	if wb.state.Direct.FocusIdx != 6 {
		t.Fatalf("Tab must skip empty history, focus = %d", wb.state.Direct.FocusIdx)
	}
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyShiftTab})
	if wb.state.Direct.FocusIdx != 4 {
		t.Fatalf("Shift-Tab must skip empty history, focus = %d", wb.state.Direct.FocusIdx)
	}
}

func TestDirectActionsKeepToolSessionsOpenButCloseSessionSelections(t *testing.T) {
	wb, calls := makeTestWorkbench(t, "loop")
	wb.state.SessionsOpen = true
	wb.state.SessionsDir = wb.home
	waitForAction := func() uiMsg {
		deadline := time.After(time.Second)
		for {
			select {
			case msg := <-wb.msgCh:
				if msg.kind == msgActionDone {
					return msg
				}
				wb.handleMsg(msg)
			case <-deadline:
				t.Fatal("timed out waiting for the Direct action")
				return uiMsg{}
			}
		}
	}
	wb.activateRow(&ListRow{Kind: "TOOL", Selectable: true, Tool: &ToolInfo{DirectAgent: "claude"}})
	toolDone := waitForAction()
	if got := (*calls)[0]; got != "direct:claude:"+wb.home {
		t.Fatalf("empty SID must be omitted from Direct tool argv: %q", got)
	}
	wb.handleMsg(toolDone)
	if !wb.state.SessionsOpen {
		t.Fatal("tool actions must leave the sessions pane open")
	}
	wb.activateRow(&ListRow{Kind: "SESSION", Selectable: true, Session: &SessionInfo{Mode: "claude-direct", SID: "sid", Dir: wb.home}})
	wb.handleMsg(waitForAction())
	if wb.state.SessionsOpen || len(*calls) != 2 || (*calls)[1] != "direct:claude:"+wb.home+":sid" {
		t.Fatalf("session action must pass the SID and close the sessions pane: %v", *calls)
	}
}
