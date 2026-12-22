package main

import (
	"bytes"
	"os"
	"regexp"
	"strings"
	"testing"
	"time"
)

var ansiEscapeRe = regexp.MustCompile(`\x1b\[[0-9;?]*[ -/]*[@-~]`)

func stripANSI(s string) string {
	return ansiEscapeRe.ReplaceAllString(s, "")
}

func assertExactFrameWidth(t *testing.T, lines []string, width, height int) {
	t.Helper()
	if len(lines) != height {
		t.Fatalf("expected %d lines, got %d", height, len(lines))
	}
	for i, line := range lines {
		plain := stripANSI(line)
		w := displayWidth(plain)
		if w != width {
			t.Errorf("row %d: displayWidth=%d want %d (plain=%q)", i, w, width, plain)
		}
	}
}

func findHit(hits []HitRect, kind HitKind, id string) (HitRect, bool) {
	for _, h := range hits {
		if h.Kind == kind && h.ID == id {
			return h, true
		}
	}
	return HitRect{}, false
}

// ── parseInputBytes tests ────────────────────────────────────────────────────

func TestParseInputBytesBasicKeysAndControls(t *testing.T) {
	in := []byte{'a', 'Z', '\r', '\n', '\t', 0x7f, 0x08, 0x01, 0x03, 0x04, 0x05, 0x0b, 0x0c, 0x11, 0x12, 0x15, 0x17, 0x18}
	evs, consumed, needMore := parseInputBytes(in, false)
	if consumed != len(in) || needMore {
		t.Fatalf("consumed=%d/%d needMore=%v", consumed, len(in), needMore)
	}
	want := []KeyCode{
		KeyRune, KeyRune, KeyEnter, KeyEnter, KeyTab, KeyBackspace, KeyBackspace,
		KeyCtrlA, KeyCtrlC, KeyCtrlD, KeyCtrlE, KeyCtrlK, KeyCtrlL, KeyCtrlQ, KeyCtrlR, KeyCtrlU, KeyCtrlW, KeyCtrlX,
	}
	if len(evs) != len(want) {
		t.Fatalf("got %d events, want %d", len(evs), len(want))
	}
	for i, wk := range want {
		if evs[i].Kind != EvKey || evs[i].Key != wk {
			t.Errorf("ev[%d]=%+v want key=%v", i, evs[i], wk)
		}
	}
	if evs[0].Rune != 'a' || evs[1].Rune != 'Z' {
		t.Errorf("unexpected runes: %q %q", evs[0].Rune, evs[1].Rune)
	}
}

func TestParseInputBytesCSINavAndShiftTab(t *testing.T) {
	cases := []struct {
		seq   string
		key   KeyCode
		shift bool
		ctrl  bool
	}{
		{"\x1b[A", KeyUp, false, false},
		{"\x1b[B", KeyDown, false, false},
		{"\x1b[C", KeyRight, false, false},
		{"\x1b[D", KeyLeft, false, false},
		{"\x1b[H", KeyHome, false, false},
		{"\x1b[F", KeyEnd, false, false},
		{"\x1b[1~", KeyHome, false, false},
		{"\x1b[7~", KeyHome, false, false},
		{"\x1b[4~", KeyEnd, false, false},
		{"\x1b[8~", KeyEnd, false, false},
		{"\x1b[3~", KeyDelete, false, false},
		{"\x1b[5~", KeyPgUp, false, false},
		{"\x1b[6~", KeyPgDn, false, false},
		{"\x1b[Z", KeyShiftTab, true, false},
		{"\x1b[1;2A", KeyUp, true, false},
		{"\x1b[1;5C", KeyRight, false, true},
		{"\x1bOA", KeyUp, false, false},
		{"\x1bOB", KeyDown, false, false},
		{"\x1bOC", KeyRight, false, false},
		{"\x1bOD", KeyLeft, false, false},
		{"\x1bOH", KeyHome, false, false},
		{"\x1bOF", KeyEnd, false, false},
	}
	for _, tc := range cases {
		evs, consumed, needMore := parseInputBytes([]byte(tc.seq), false)
		if consumed != len(tc.seq) || needMore || len(evs) != 1 {
			t.Errorf("seq %q: consumed=%d needMore=%v evs=%+v", tc.seq, consumed, needMore, evs)
			continue
		}
		if evs[0].Kind != EvKey || evs[0].Key != tc.key || evs[0].Shift != tc.shift || evs[0].Ctrl != tc.ctrl {
			t.Errorf("seq %q: got %+v want key=%v shift=%v ctrl=%v", tc.seq, evs[0], tc.key, tc.shift, tc.ctrl)
		}
	}
}

func TestParseInputBytesLoneEscDisambiguation(t *testing.T) {
	// Without escExpired: must wait for more bytes.
	evs, consumed, needMore := parseInputBytes([]byte{0x1b}, false)
	if len(evs) != 0 || consumed != 0 || !needMore {
		t.Fatalf("unexpired lone esc: evs=%+v consumed=%d needMore=%v", evs, consumed, needMore)
	}

	// With escExpired: emits KeyEsc cleanly.
	evs, consumed, needMore = parseInputBytes([]byte{0x1b}, true)
	if len(evs) != 1 || consumed != 1 || needMore || evs[0].Key != KeyEsc {
		t.Fatalf("expired lone esc: evs=%+v consumed=%d needMore=%v", evs, consumed, needMore)
	}

	// Key followed by lone esc: consumes key and asks for more on trailing esc.
	evs, consumed, needMore = parseInputBytes([]byte{'q', 0x1b}, false)
	if len(evs) != 1 || evs[0].Rune != 'q' || consumed != 1 || !needMore {
		t.Fatalf("q + lone esc: evs=%+v consumed=%d needMore=%v", evs, consumed, needMore)
	}
}

func TestParseInputBytesSGRMouse(t *testing.T) {
	// Left press at 1-based (10, 5) -> 0-based (9, 4)
	evs, consumed, needMore := parseInputBytes([]byte("\x1b[<0;10;5M"), false)
	if needMore || consumed != 10 || len(evs) != 1 {
		t.Fatalf("press: consumed=%d needMore=%v evs=%+v", consumed, needMore, evs)
	}
	if evs[0].Kind != EvMouse || evs[0].Mouse != MousePress || evs[0].X != 9 || evs[0].Y != 4 || evs[0].Shift || evs[0].Ctrl {
		t.Fatalf("press mismatch: %+v", evs[0])
	}

	// Left release with Shift+Ctrl (0 + 4 + 16 = 20)
	evs, _, _ = parseInputBytes([]byte("\x1b[<20;1;1m"), false)
	if len(evs) != 1 || evs[0].Mouse != MouseRelease || evs[0].X != 0 || evs[0].Y != 0 || !evs[0].Shift || !evs[0].Ctrl {
		t.Fatalf("release mismatch: %+v", evs)
	}

	// Wheel up (64) and wheel down (65)
	evs, _, _ = parseInputBytes([]byte("\x1b[<64;40;12M\x1b[<65;40;12M"), false)
	if len(evs) != 2 || evs[0].Mouse != MouseWheelUp || evs[1].Mouse != MouseWheelDown {
		t.Fatalf("wheel mismatch: %+v", evs)
	}

	// Motion event (bit 32 set: 32, 35) must be ignored cleanly without emitting events.
	motion := []byte("\x1b[<35;15;8M\x1b[<32;16;8M")
	evs, consumed, needMore = parseInputBytes(motion, false)
	if consumed != len(motion) || needMore || len(evs) != 0 {
		t.Fatalf("motion should be ignored: consumed=%d needMore=%v evs=%+v", consumed, needMore, evs)
	}
}

func TestParseInputBytesBracketedPaste(t *testing.T) {
	partial := []byte("\x1b[200~hello world")
	evs, consumed, needMore := parseInputBytes(partial, false)
	if len(evs) != 0 || consumed != 0 || !needMore {
		t.Fatalf("partial paste should wait: evs=%+v consumed=%d needMore=%v", evs, consumed, needMore)
	}

	full := []byte("\x1b[200~hello \u4e2d\u6587\x1b[201~x")
	evs, consumed, needMore = parseInputBytes(full, false)
	if consumed != len(full) || needMore || len(evs) != 2 {
		t.Fatalf("full paste: consumed=%d needMore=%v evs=%+v", consumed, needMore, evs)
	}
	if evs[0].Kind != EvPaste || evs[0].Text != "hello \u4e2d\u6587" {
		t.Fatalf("paste payload mismatch: %+v", evs[0])
	}
	if evs[1].Kind != EvKey || evs[1].Key != KeyRune || evs[1].Rune != 'x' {
		t.Fatalf("trailing key mismatch: %+v", evs[1])
	}
}

func TestParseInputBytesUTF8AndUnknownCSI(t *testing.T) {
	// Multi-byte UTF-8 runes (CJK via unicode escapes + emoji)
	utf8In := []byte("\u4e2d\u6587\U0001f4c1")
	evs, consumed, needMore := parseInputBytes(utf8In, false)
	if consumed != len(utf8In) || needMore || len(evs) != 3 {
		t.Fatalf("utf8: consumed=%d needMore=%v evs=%+v", consumed, needMore, evs)
	}
	if evs[0].Rune != '\u4e2d' || evs[1].Rune != '\u6587' || evs[2].Rune != '\U0001f4c1' {
		t.Fatalf("utf8 runes mismatch: %+v", evs)
	}

	// Truncated UTF-8 waits when !escExpired
	evs, consumed, needMore = parseInputBytes(utf8In[:2], false)
	if len(evs) != 0 || consumed != 0 || !needMore {
		t.Fatalf("truncated utf8 should wait: evs=%+v consumed=%d needMore=%v", evs, consumed, needMore)
	}

	// Unknown CSI, OSC, and truncated CSI must never leak garbage bytes as typed chars.
	unknown := []byte("\x1b[99;2u\x1b]0;title\x07\x1b[12;34qok")
	evs, consumed, needMore = parseInputBytes(unknown, false)
	if consumed != len(unknown) || needMore || len(evs) != 2 {
		t.Fatalf("unknown seqs: consumed=%d needMore=%v evs=%+v", consumed, needMore, evs)
	}
	if evs[0].Rune != 'o' || evs[1].Rune != 'k' {
		t.Fatalf("expected only 'o','k' after unknown seqs, got %+v", evs)
	}

	// Truncated CSI: waits if !escExpired, consumed cleanly if escExpired.
	truncCSI := []byte("\x1b[1;5")
	evs, consumed, needMore = parseInputBytes(truncCSI, false)
	if len(evs) != 0 || consumed != 0 || !needMore {
		t.Fatalf("truncated CSI wait: evs=%+v consumed=%d needMore=%v", evs, consumed, needMore)
	}
	evs, consumed, needMore = parseInputBytes(truncCSI, true)
	if len(evs) != 0 || consumed != len(truncCSI) || needMore {
		t.Fatalf("truncated CSI expired: evs=%+v consumed=%d needMore=%v", evs, consumed, needMore)
	}
}

func TestEnterSequenceHasNoMouseMotionTracking(t *testing.T) {
	if strings.Contains(termEnterSeq, "?1002h") || strings.Contains(termEnterSeq, "?1003h") {
		t.Fatalf("termEnterSeq must never enable motion tracking (?1002h/?1003h): %q", termEnterSeq)
	}
	for _, must := range []string{"?1049h", "?25l", "?1000h", "?1006h", "?2004h"} {
		if !strings.Contains(termEnterSeq, must) {
			t.Fatalf("termEnterSeq missing %s: %q", must, termEnterSeq)
		}
	}
}

// ── renderFrame & row builder tests ──────────────────────────────────────────

func sampleAppState() *AppState {
	windows := []WindowInfo{
		{Index: "1", Name: "alpha", Proj: "/tmp/work/alpha", SID: "sid-1", Active: true, Title: "Refactor \u4e2d\u6587 API"},
		{Index: "3", Name: "beta", Proj: "/tmp/work/beta", SID: "sid-2", Bell: true, Title: "Fix build", Tool: "direct-claude"},
		{Index: "4", Name: "codex-w", Proj: "/tmp/work/gamma", Title: "Codex run", Tool: "direct-codex"},
		{Index: "5", Name: "monitor", Title: "System Monitor", Tool: "htop"},
	}
	projects := []ProjectInfo{
		{
			CWD:         "/tmp/work/alpha",
			Meta:        "2m ago · 4 sess",
			OpenWin:     "1",
			Clients:     []string{"claude-gw", "codex"},
			OpenWindows: []OpenWindowTag{{Index: "1", Mode: "claude-gw"}},
		},
		{
			CWD:     "/tmp/other/alpha",
			Meta:    "1h ago · 2 sess",
			Clients: []string{"agy"},
		},
	}
	tools := []ToolInfo{
		{Name: "direct-claude", Label: "Claude Direct", DirectAgent: "claude", OpenWin: "3"},
		{Name: "htop", Label: "System Monitor", Cmd: "htop", OpenWin: "5"},
		{Name: "warn", Label: "Bad entry line 2", IsWarning: true},
	}
	dirs := []DirEntryInfo{
		{Path: "/tmp", Name: "..", IsParent: true},
		{Path: "/tmp/work/alpha", Name: "alpha", Depth: 0, HasChildren: true, Expanded: true},
		{Path: "/tmp/work/alpha/sub", Name: "sub", Depth: 1, HasChildren: false},
	}
	sessions := []SessionInfo{
		{SID: "sid-1", WinIndex: "1", Title: "Refactor \u4e2d\u6587 API", Meta: "2m ago", IsOpen: true, Mode: "claude-gw"},
		{SID: "sid-9", Title: "History chat", Meta: "1d ago · 12K", Mode: "claude-gw"},
		{SID: "agy-7", Title: "AGY direct run", Meta: "5 steps", Provider: "agy", Mode: "agy"},
	}

	st := &AppState{
		Mode:        "loop",
		BrowseDir:   "/tmp/work",
		Windows:     windows,
		Projects:    projects,
		Tools:       tools,
		DirEntries:  dirs,
		SessionsDir: "/tmp/work/alpha",
		Sessions:    sessions,
		ActiveTab:   "running",
		LastSection: "running",
		FocusedArea: "running",
		Lists:       make(map[string]*ListViewState),
	}
	wb := Workbench{state: st, width: 120, height: 36}
	st.SessionsOpen = true
	for _, section := range []string{"running", "tools", "recent", "dirs", "sessions"} {
		st.Lists[section] = &ListViewState{Index: -1}
		wb.rebuildSection(section, nil, "")
	}
	st.SessionsOpen = false
	return st
}

func TestRenderFrameWideLayoutAndHits(t *testing.T) {
	st := sampleAppState()
	st.Toast = &ToastState{Text: "Refreshed \u4e2d\u6587", Severity: "info", ExpiresAt: time.Now().Add(time.Minute)}

	out := renderFrame(st, 140, 40)
	assertExactFrameWidth(t, out.Lines, 140, 40)

	// Window indices 1,3,4,5 have a gap -> btn-compact must be present.
	if _, ok := findHit(out.Hits, HitButton, "btn-compact"); !ok {
		t.Errorf("expected btn-compact hit when window indices have a gap")
	}
	for _, id := range []string{"btn-shell", "btn-mkdir", "btn-new", "btn-history", "btn-direct", "btn-home", "btn-root"} {
		if _, ok := findHit(out.Hits, HitButton, id); !ok {
			t.Errorf("missing expected button hit %q", id)
		}
	}
	if _, ok := findHit(out.Hits, HitFilter, "filter"); !ok {
		t.Errorf("missing filter hit rect")
	}
	for _, sec := range []string{"running", "tools", "recent", "dirs"} {
		if out.ListHeight[sec] <= 0 {
			t.Errorf("expected positive ListHeight[%q], got %d", sec, out.ListHeight[sec])
		}
		r := out.ListRects[sec]
		if r[2] <= r[0] || r[3] <= r[1] {
			t.Errorf("invalid ListRects[%q]=%v", sec, r)
		}
	}

	// Verify footer safety: no Ctrl+Q / Esc / x key hints in footer line.
	footerPlain := stripANSI(out.Lines[37])
	if strings.Contains(footerPlain, "Ctrl+Q") || strings.Contains(footerPlain, "Esc") {
		t.Errorf("footer must not contain exit/detach bindings: %q", footerPlain)
	}

	// Without window index gap, btn-compact must NOT appear.
	st.Windows = []WindowInfo{{Index: "1", Title: "One"}, {Index: "2", Title: "Two"}}
	wb := Workbench{state: st, width: 140, height: 40}
	wb.rebuildSection("running", nil, "")
	outNoGap := renderFrame(st, 140, 40)
	assertExactFrameWidth(t, outNoGap.Lines, 140, 40)
	if _, ok := findHit(outNoGap.Hits, HitButton, "btn-compact"); ok {
		t.Errorf("btn-compact should not be rendered when window indices are contiguous")
	}
}

func TestRenderFrameNarrowAndTiny(t *testing.T) {
	st := sampleAppState()
	st.FocusedArea = "filter"
	st.FilterQuery = "abc\u4e2d"
	st.FilterCursor = 4

	for _, tab := range []string{"running", "recent", "dirs", "tools"} {
		st.ActiveTab = tab
		out := renderFrame(st, 72, 24)
		assertExactFrameWidth(t, out.Lines, 72, 24)
		if !out.ShowCursor {
			t.Errorf("tab %s: expected ShowCursor=true when filter focused", tab)
		}
		for _, id := range []string{"tab-running", "tab-recent", "tab-dirs", "tab-tools"} {
			if _, ok := findHit(out.Hits, HitButton, id); !ok {
				t.Errorf("tab %s: missing tab hit %q", tab, id)
			}
		}
		if out.ListHeight[tab] <= 0 {
			t.Errorf("tab %s: expected positive ListHeight, got %d", tab, out.ListHeight[tab])
		}
	}

	// Tiny terminal must never panic and must maintain exact line widths.
	st.FocusedArea = "running"
	outTiny := renderFrame(st, 40, 12)
	assertExactFrameWidth(t, outTiny.Lines, 40, 12)

	// Extreme tiny edge case.
	outMin := renderFrame(st, 10, 5)
	assertExactFrameWidth(t, outMin.Lines, 10, 5)
}

func TestRenderFrameSessionsSubview(t *testing.T) {
	st := sampleAppState()
	st.SessionsOpen = true
	st.FocusedArea = "sessions"

	// Wide
	outWide := renderFrame(st, 140, 40)
	assertExactFrameWidth(t, outWide.Lines, 140, 40)
	for _, id := range []string{"btn-back", "btn-sess-direct", "btn-sess-new"} {
		if _, ok := findHit(outWide.Hits, HitButton, id); !ok {
			t.Errorf("wide sessions: missing button hit %q", id)
		}
	}
	if outWide.ListHeight["sessions"] <= 0 {
		t.Errorf("wide sessions: expected positive ListHeight[sessions]")
	}

	// Narrow (tab bar hidden when sessions open)
	outNarrow := renderFrame(st, 72, 24)
	assertExactFrameWidth(t, outNarrow.Lines, 72, 24)
	if _, ok := findHit(outNarrow.Hits, HitButton, "tab-running"); ok {
		t.Errorf("narrow sessions: tab bar should be hidden")
	}
	if _, ok := findHit(outNarrow.Hits, HitButton, "btn-back"); !ok {
		t.Errorf("narrow sessions: missing btn-back hit")
	}
}

func TestRenderFrameModalsBlockBackgroundHits(t *testing.T) {
	st := sampleAppState()

	// 1. Confirm modal
	st.Modal = ModalConfirm
	st.Confirm = ConfirmModalState{
		Title:        ui("confirm.kill_session_title"),
		Target:       "#1 Refactor",
		Detail:       ui("confirm.kill_session_detail"),
		ConfirmLabel: ui("confirm.kill_label"),
		FocusIdx:     0,
	}
	outConfirm := renderFrame(st, 120, 32)
	assertExactFrameWidth(t, outConfirm.Lines, 120, 32)
	if _, ok := findHit(outConfirm.Hits, HitButton, "btn-shell"); ok {
		t.Errorf("confirm modal must block background hits")
	}
	if _, ok := findHit(outConfirm.Hits, HitModalButton, "modal-cancel"); !ok {
		t.Errorf("missing modal-cancel hit")
	}
	if _, ok := findHit(outConfirm.Hits, HitModalButton, "modal-confirm"); !ok {
		t.Errorf("missing modal-confirm hit")
	}

	// 2. Mkdir modal
	st.Modal = ModalMkdir
	st.Mkdir = MkdirModalState{
		ParentDir: "/tmp/work",
		Input:     "new-\u4e2d",
		Cursor:    5,
		Error:     ui("backend.dirname_empty"),
		FocusIdx:  0,
	}
	outMkdir := renderFrame(st, 120, 32)
	assertExactFrameWidth(t, outMkdir.Lines, 120, 32)
	if !outMkdir.ShowCursor {
		t.Errorf("mkdir modal with FocusIdx=0 must show cursor")
	}
	if _, ok := findHit(outMkdir.Hits, HitModalInput, "modal-input"); !ok {
		t.Errorf("missing modal-input hit")
	}
	if _, ok := findHit(outMkdir.Hits, HitModalButton, "modal-cancel"); !ok {
		t.Errorf("missing modal-cancel hit")
	}
	if _, ok := findHit(outMkdir.Hits, HitModalButton, "modal-create"); !ok {
		t.Errorf("missing modal-create hit")
	}

	// 3. Direct modal with history rows
	st.Modal = ModalDirect
	st.Direct = DirectModalState{
		TargetDir: "/tmp/work",
		ResumeSID: "sid-1",
		List: ListViewState{Rows: []ListRow{
			renderDirectSessionRow(DirectSessionInfo{Agent: "agy", SID: "s1", Title: "AGY \u4e2d\u6587 task", CWD: "/tmp/work", Meta: "3 steps", IsCWDMatch: true}),
			renderDirectSessionRow(DirectSessionInfo{Agent: "codex", SID: "s2", Title: "Codex fix", CWD: "/tmp/other", Meta: "1h ago"}),
		}, Index: 0},
		FocusIdx: 5,
	}
	outDirect := renderFrame(st, 120, 36)
	assertExactFrameWidth(t, outDirect.Lines, 120, 36)
	for _, id := range []string{"direct-0", "direct-1", "direct-2", "direct-3", "direct-4", "direct-cancel"} {
		if _, ok := findHit(outDirect.Hits, HitModalButton, id); !ok {
			t.Errorf("direct modal missing hit %q", id)
		}
	}
	histHits := 0
	for _, h := range outDirect.Hits {
		if h.Kind == HitModalListRow {
			histHits++
		}
	}
	if histHits != 2 {
		t.Errorf("direct modal expected 2 HitModalListRow hits, got %d", histHits)
	}
}

func TestRowProjectionFilteringAndEmptyStates(t *testing.T) {
	st := sampleAppState()
	st.SessionsOpen = true
	wb := Workbench{state: st, width: 120, height: 36}
	rowsFor := func(section, query string) []ListRow {
		wb.rebuildSection(section, compileQuery(query), "")
		return st.Lists[section].Rows
	}

	// Filter match
	if rows := rowsFor("running", "codex"); len(rows) != 1 || rows[0].Kind != "WIN" {
		t.Errorf("expected 1 codex window row, got %+v", rows)
	}
	// Filter miss
	if rows := rowsFor("running", "nomatch-xyz"); len(rows) != 1 || rows[0].Kind != "EMPTY" || rows[0].Key != "empty:running:filter" {
		t.Errorf("expected empty filter row, got %+v", rows)
	}
	// Empty input
	st.Windows = nil
	if rows := rowsFor("running", ""); len(rows) != 1 || rows[0].Key != "empty:running" {
		t.Errorf("expected empty running row, got %+v", rows)
	}

	// Tools: warning shown when unfiltered, hidden when filtered.
	if rows := rowsFor("tools", ""); len(rows) != 3 || rows[2].Kind != "WARN" || rows[2].Selectable {
		t.Errorf("unfiltered tools should include non-selectable warning: %+v", rows)
	}
	if rows := rowsFor("tools", "htop"); len(rows) != 1 || rows[0].Kind != "TOOL" {
		t.Errorf("filtered tools should exclude warning: %+v", rows)
	}

	// Recent: duplicate basename disambiguation
	recRows := rowsFor("recent", "")
	if len(recRows) != 2 {
		t.Fatalf("expected 2 recent rows, got %d", len(recRows))
	}
	var joined strings.Builder
	for _, sp := range recRows[0].Main {
		joined.WriteString(sp.Text)
	}
	if !strings.Contains(joined.String(), "(work)") {
		t.Errorf("expected duplicate basename disambiguation (work), got %q", joined.String())
	}

	// Dirs: filter hides parent row; error outranks filter miss.
	dirRows := rowsFor("dirs", "sub")
	if len(dirRows) != 1 || dirRows[0].Dir == nil || dirRows[0].Dir.Name != "sub" {
		t.Errorf("dir filter mismatch: %+v", dirRows)
	}
	st.DirEntries, st.DirErr = nil, "permission denied"
	errRows := rowsFor("dirs", "sub")
	if len(errRows) != 1 || errRows[0].Key != "empty:dirs:err" {
		t.Errorf("dir error should outrank filter miss: %+v", errRows)
	}

	// Sessions filter
	sessRows := rowsFor("sessions", "agy")
	if len(sessRows) != 1 || sessRows[0].Key != "sess:agy:agy-7" {
		t.Errorf("session filter mismatch: %+v", sessRows)
	}
}

func TestFlushLineDiffAndSyncOutput(t *testing.T) {
	// Verify line-diff buffer semantics using a pipe-backed Terminal.
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatalf("pipe failed: %v", err)
	}
	defer r.Close()
	defer w.Close()

	term := &Terminal{outFile: w}
	lines1 := []string{"row0", "row1", "row2"}
	term.Flush(lines1, 3, 1, true)
	buf1 := make([]byte, 4096)
	n1, _ := r.Read(buf1)
	s1 := string(buf1[:n1])
	if !strings.HasPrefix(s1, "\x1b[?2026h") || !strings.HasSuffix(s1, "\x1b[?2026l") {
		t.Fatalf("missing DEC 2026 sync markers: %q", s1)
	}
	if !strings.Contains(s1, "\x1b[2;4H\x1b[?25h") {
		t.Fatalf("missing cursor positioning/show: %q", s1)
	}

	// Second flush with only row1 changed: must NOT rewrite row0 or row2.
	lines2 := []string{"row0", "ROW1-CHANGED", "row2"}
	term.Flush(lines2, 0, 0, false)
	buf2 := make([]byte, 4096)
	n2, _ := r.Read(buf2)
	s2 := string(buf2[:n2])
	if bytes.Contains(buf2[:n2], []byte("row0")) || bytes.Contains(buf2[:n2], []byte("row2")) {
		t.Fatalf("unchanged rows should not be rewritten: %q", s2)
	}
	if !strings.Contains(s2, "ROW1-CHANGED") {
		t.Fatalf("changed row missing: %q", s2)
	}

	// ForceFullRepaint must rewrite all rows.
	term.ForceFullRepaint()
	term.Flush(lines2, 0, 0, false)
	buf3 := make([]byte, 4096)
	n3, _ := r.Read(buf3)
	if !bytes.Contains(buf3[:n3], []byte("row0")) || !bytes.Contains(buf3[:n3], []byte("row2")) {
		t.Fatalf("ForceFullRepaint should rewrite all rows: %q", string(buf3[:n3]))
	}
}
