// State-machine and interaction unit tests for the native workbench controller.
package main

import (
	"os"
	"path/filepath"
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
		ListWindows: func() []WindowInfo {
			return []WindowInfo{
				{Index: "1", Name: "alpha", Proj: projA, SID: "sid-1", Title: "Alpha Work", Active: true},
				{Index: "3", Name: "beta", Proj: projB, SID: "sid-3", Title: "Beta Alert", Bell: true},
			}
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
		ListSessions: func(dir string) []SessionInfo {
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
		SwitchWindow: func(idx string) (bool, string) {
			calls = append(calls, "win:"+idx)
			return true, ""
		},
		NewSession: func(dir string) (bool, string) {
			calls = append(calls, "new:"+dir)
			return true, ""
		},
		ResumeSession: func(sid, dir string) (bool, string) {
			calls = append(calls, "resume:"+sid+":"+dir)
			return true, ""
		},
		OpenTool: func(name string) (bool, string) {
			calls = append(calls, "tool:"+name)
			return true, ""
		},
		OpenDirect: func(agent, dir, sid string) (bool, string) {
			calls = append(calls, "direct:"+agent+":"+dir+":"+sid)
			return true, ""
		},
		OpenShell: func() (bool, string) {
			calls = append(calls, "shell")
			return true, ""
		},
		KillWindow: func(idx string) (bool, string) {
			calls = append(calls, "kill:"+idx)
			return true, ""
		},
		CompactWindows: func() (bool, string) {
			calls = append(calls, "compact")
			return true, ""
		},
		DetachClient: func() (bool, string) {
			calls = append(calls, "detach")
			return true, ""
		},
		Mkdir: mkdirOne,
		Rmdir: rmdirOne,
	}

	wb := newWorkbench(mode, root, "", root, ops)
	wb.setSize(120, 36)
	wb.loadDirsSync()
	snap := fetchSnapshotParallel(ops, "", false)
	wb.handleMsg(uiMsg{kind: msgSnapshot, gen: wb.refreshGen, snap: snap})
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
	if len(*calls) == 0 || (*calls)[0] != "kill:1" {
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
	for _, row := range wb.state.Lists["dirs"].Rows {
		if row.Dir != nil && row.Dir.Name == "nested" {
			t.Fatalf("expected Left arrow to collapse alpha")
		}
	}

	// Direct modal hotkey '3' launches AGY directly.
	wb.handleKey(TermEvent{Kind: EvKey, Key: KeyRune, Rune: 'd'})
	drainMessages(wb, 30*time.Millisecond)
	if wb.state.Modal != ModalDirect || len(wb.state.Direct.Sessions) != 1 {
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
