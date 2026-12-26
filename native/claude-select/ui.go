// Interactive TUI workbench controller and event loop for claude-select.
package main

import (
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

type uiMsgKind int

const (
	msgSnapshot uiMsgKind = iota
	msgSessions
	msgDirs
	msgActionDone
	msgMkdirDone
	msgRmdirDone
	msgKillDone
	msgCompactDone
	msgRefreshTrigger
	msgDebounceFire
	msgToastExpire
	msgDirectSessions
)

type uiMsg struct {
	kind           uiMsgKind
	gen            int
	dirGen         int
	snap           Snapshot
	dirResolved    string
	dirEntries     []DirEntryInfo
	dirErr         string
	dirPreserveKey string
	sessions       []SessionInfo
	sessDir        string
	directSess     []DirectSessionInfo
	ok             bool
	detail         string
	errPrefix      string
	name           string
	winIdx         string
	winTitle       string
	exitOnce       bool
	closeSess      bool
}

type BackendOps struct {
	ListWindows        func(withModes bool) ([]WindowInfo, map[string]OpenWindowTag)
	ListRecent         func() []ProjectInfo
	ListTools          func() []ToolInfo
	ListSessions       func(dir string, knownModes map[string]OpenWindowTag) []SessionInfo
	ListDirectSessions func(dir string) []DirectSessionInfo
	ListDirs           func(bdir string, expanded map[string]bool) (string, []DirEntryInfo, string)
	SaveBrowseDir      func(dir string)
	Action             func(args ...string) (bool, string)
	Mkdir              func(parent, name string) (bool, string)
	Rmdir              func(target string) (bool, string)
	PublishSocket      func(sockPath string) bool
	UnpublishSocket    func() bool
	SyncNames          func()
}

func newDefaultBackendOps(ctx *SelectContext, resolver *TitleResolver) *BackendOps {
	action := func(args ...string) (bool, string) {
		rc := runAction(ctx, args)
		if rc == 0 {
			return true, ""
		}
		verb := ""
		if len(args) > 0 {
			verb = args[0]
		}
		return false, ui("backend.action_failed", "verb", verb, "rc", strconv.Itoa(rc))
	}
	return &BackendOps{
		ListWindows: func(withModes bool) ([]WindowInfo, map[string]OpenWindowTag) {
			return scanWindows(ctx, resolver, withModes)
		},
		ListRecent: func() []ProjectInfo {
			return listProjects(ctx.ClaudeDir, excludedProjectCWDs(ctx.Env, ctx.Home), true, ctx.Home, ctx.StateDir, float64(time.Now().Unix()))
		},
		ListTools: func() []ToolInfo {
			reg := readToolRegistry(ctx.ToolsFile, ctx.Home)
			direct := directToolEntries()
			out := make([]ToolInfo, 0, len(reg)+len(direct))
			out = append(out, reg...)
			out = append(out, direct...)
			return out
		},
		ListSessions: func(dir string, knownModes map[string]OpenWindowTag) []SessionInfo {
			if knownModes == nil {
				knownModes = openSessionWindowModes(ctx)
			}
			return listSessions(resolver, dir, knownModes, true, ctx.Home, ctx.StateDir, float64(time.Now().Unix()))
		},
		ListDirectSessions: func(dir string) []DirectSessionInfo {
			return listDirectSessions(dir, ctx.Home, 16, float64(time.Now().Unix()))
		},
		ListDirs: func(bdir string, expanded map[string]bool) (string, []DirEntryInfo, string) {
			return scanDirectories(bdir, ctx.Home, expanded, 4)
		},
		SaveBrowseDir: func(dir string) {
			saveLastBrowseDir(dir, ctx.StateDir)
		},
		Action: action,
		Mkdir:  mkdirOne,
		Rmdir:  rmdirOne,
		PublishSocket: func(sockPath string) bool {
			return ctx.Tmux.OK("set-option", "-t", "="+ctx.Session+":", "--", fzfSocketOption, sockPath)
		},
		UnpublishSocket: func() bool {
			return ctx.Tmux.OK("set-option", "-ut", "="+ctx.Session+":", fzfSocketOption)
		},
		SyncNames: func() {
			syncNames(ctx, resolver)
		},
	}
}

func fetchSnapshotParallel(ops *BackendOps, sessionsDir string, includeSessions bool) Snapshot {
	var (
		wg       sync.WaitGroup
		windows  []WindowInfo
		projects []ProjectInfo
		tools    []ToolInfo
		sessions []SessionInfo
	)
	withSessions := includeSessions && sessionsDir != ""
	wg.Add(3)
	go func() {
		defer wg.Done()
		var openModes map[string]OpenWindowTag
		windows, openModes = ops.ListWindows(withSessions)
		if withSessions {
			sessions = ops.ListSessions(sessionsDir, openModes)
		}
	}()
	go func() {
		defer wg.Done()
		projects = ops.ListRecent()
	}()
	go func() {
		defer wg.Done()
		tools = ops.ListTools()
	}()
	wg.Wait()
	return Snapshot{
		Windows:     windows,
		Projects:    attachOpenWindows(projects, windows),
		Tools:       attachOpenToolWindows(tools, windows),
		Sessions:    sessions,
		SessionsDir: sessionsDir,
		HasSessions: includeSessions,
	}
}

type Workbench struct {
	state           *AppState
	ops             *BackendOps
	home            string
	msgCh           chan uiMsg
	width           int
	height          int
	lastRender      RenderOutput
	refreshGen      int
	sessionsGen     int
	directGen       int
	dirsGen         int
	dirtySections   map[string]bool
	debounceTimer   *time.Timer
	toastTimer      *time.Timer
	exiting         bool
	exitCode        int
	didInitialFocus bool
	sockSrv         *RefreshSocketServer
}

func newWorkbench(mode, startDir, dirFile, home string, ops *BackendOps) *Workbench {
	if mode != "once" && mode != "loop" {
		mode = "loop"
	}
	bdir := filepath.Clean(startDir)
	if startDir == "" || !isDir(bdir) {
		if isDir(home) {
			bdir = home
		} else {
			bdir = "/"
		}
	}
	lists := map[string]*ListViewState{
		"running":  {Index: -1, LastClickIndex: -1},
		"tools":    {Index: -1, LastClickIndex: -1},
		"recent":   {Index: -1, LastClickIndex: -1},
		"dirs":     {Index: -1, LastClickIndex: -1},
		"sessions": {Index: -1, LastClickIndex: -1},
	}
	st := &AppState{
		Mode:           mode,
		DirFile:        dirFile,
		BrowseDir:      bdir,
		ExpandedDirs:   make(map[string]bool),
		SessionsReturn: "recent",
		ActiveTab:      "running",
		LastSection:    "running",
		FocusedArea:    "running",
		Lists:          lists,
	}
	return &Workbench{
		state:         st,
		ops:           ops,
		home:          home,
		msgCh:         make(chan uiMsg, 64),
		width:         120,
		height:        36,
		dirtySections: make(map[string]bool),
	}
}

func (wb *Workbench) setSize(w, h int) {
	if w <= 0 {
		w = 80
	}
	if h <= 0 {
		h = 24
	}
	wasNarrow := wb.state.IsNarrow
	narrow := w < narrowBreakpoint
	wb.width = w
	wb.height = h
	wb.state.IsNarrow = narrow
	enteringNarrow := narrow && !wasNarrow
	if enteringNarrow {
		for _, t := range tabOrder {
			if t == wb.state.LastSection {
				wb.state.ActiveTab = t
				break
			}
		}
		if wb.state.Modal == ModalNone && wb.state.FocusedArea != "filter" {
			if wb.state.SessionsOpen {
				wb.state.FocusedArea = "sessions"
			} else {
				wb.state.FocusedArea = wb.state.ActiveTab
			}
		}
	}
	wb.ensureVisibleSectionsFresh()
}

func (wb *Workbench) applyDirs(resolved string, entries []DirEntryInfo, errStr string) {
	wb.state.BrowseDir = resolved
	prefix := "/"
	if resolved != "/" {
		prefix = resolved + string(os.PathSeparator)
	}
	cleaned := make(map[string]bool, len(wb.state.ExpandedDirs))
	for p := range wb.state.ExpandedDirs {
		if strings.HasPrefix(p, prefix) && isDir(p) {
			cleaned[p] = true
		}
	}
	wb.state.ExpandedDirs = cleaned
	wb.state.DirEntries = entries
	wb.state.DirErr = errStr
}

func (wb *Workbench) triggerDirsAsync(preserveKey string) {
	wb.dirsGen++
	gen, bdir, expCopy := wb.dirsGen, wb.state.BrowseDir, map[string]bool{}
	for k, v := range wb.state.ExpandedDirs {
		expCopy[k] = v
	}
	go func() {
		resolved, entries, errStr := wb.ops.ListDirs(bdir, expCopy)
		wb.msgCh <- uiMsg{kind: msgDirs, dirGen: gen, dirResolved: resolved, dirEntries: entries, dirErr: errStr, dirPreserveKey: preserveKey}
	}()
}

func (wb *Workbench) setRows(section string, rows []ListRow, preserveKey string) {
	lv := wb.state.Lists[section]
	if lv == nil {
		return
	}
	targetKey := preserveKey
	if targetKey == "" {
		if row := lv.highlightedRow(); row != nil && row.Selectable {
			targetKey = row.Key
		}
	}
	lv.Rows = rows
	lv.LastClickIndex = -1
	newIdx := -1
	if targetKey != "" {
		for i := range rows {
			if rows[i].Selectable && rows[i].Key == targetKey {
				newIdx = i
				break
			}
		}
	}
	if newIdx < 0 {
		for i := range rows {
			if rows[i].Selectable {
				newIdx = i
				break
			}
		}
	}
	lv.Index = newIdx
	lv.clampScroll(wb.listVisibleHeight(section))
}

func (lv *ListViewState) highlightedRow() *ListRow {
	if lv == nil || lv.Index < 0 || lv.Index >= len(lv.Rows) {
		return nil
	}
	return &lv.Rows[lv.Index]
}

func (lv *ListViewState) clampScroll(viewHeight int) {
	if lv == nil {
		return
	}
	if viewHeight < 1 {
		viewHeight = 1
	}
	if lv.Index < 0 {
		lv.Scroll = 0
		return
	}
	if lv.Index < lv.Scroll {
		lv.Scroll = lv.Index
	}
	if lv.Index >= lv.Scroll+viewHeight {
		lv.Scroll = lv.Index - viewHeight + 1
	}
	maxScroll := len(lv.Rows) - viewHeight
	if maxScroll < 0 {
		maxScroll = 0
	}
	if lv.Scroll > maxScroll {
		lv.Scroll = maxScroll
	}
	if lv.Scroll < 0 {
		lv.Scroll = 0
	}
}

func (lv *ListViewState) moveSelection(delta int, viewHeight int) bool {
	if lv == nil || len(lv.Rows) == 0 {
		return false
	}
	selectable := make([]int, 0, len(lv.Rows))
	for i := range lv.Rows {
		if lv.Rows[i].Selectable {
			selectable = append(selectable, i)
		}
	}
	if len(selectable) == 0 {
		return false
	}
	curPos := -1
	for pos, idx := range selectable {
		if idx == lv.Index {
			curPos = pos
			break
		}
	}
	var target int
	if curPos < 0 {
		if delta >= 0 {
			target = selectable[0]
		} else {
			target = selectable[len(selectable)-1]
		}
	} else {
		nextPos := curPos + delta
		if nextPos < 0 {
			nextPos = 0
		}
		if nextPos >= len(selectable) {
			nextPos = len(selectable) - 1
		}
		target = selectable[nextPos]
	}
	changed := target != lv.Index
	lv.Index = target
	lv.clampScroll(viewHeight)
	return changed
}

func (wb *Workbench) listVisibleHeight(section string) int {
	if wb.lastRender.ListHeight != nil {
		if h := wb.lastRender.ListHeight[section]; h > 0 {
			return h
		}
	}
	if wb.height > 10 {
		return wb.height / 3
	}
	return 6
}

func (wb *Workbench) rebuildSection(section string, terms []string, preserveKey string) {
	delete(wb.dirtySections, section)
	var rows []ListRow
	switch section {
	case "running":
		rows = projectListRows(wb.state.Windows, terms, "empty:running", ui("empty.running"), "empty:running:filter", ui("empty.running_filter"), "", "",
			func(w WindowInfo) bool {
				return matchesTerms(terms, w.Title, w.Name, w.Proj, w.Index, w.SID, modeSearchTerms(w.clientMode()))
			}, renderWindowRow)
	case "tools":
		rows = projectListRows(wb.state.Tools, terms, "empty:tools", ui("empty.tools"), "empty:tools:filter", ui("empty.tools_filter"), "", "",
			func(t ToolInfo) bool { return (t.IsWarning && len(terms) == 0) || matchesTerms(terms, t.Label, t.Name) }, renderToolRow)
	case "recent":
		counts, dupNames := make(map[string]int, len(wb.state.Projects)), make(map[string]bool)
		for _, p := range wb.state.Projects {
			base := pathBasename(p.CWD)
			if base == "" {
				base = p.CWD
			}
			if counts[base]++; counts[base] > 1 {
				dupNames[base] = true
			}
		}
		rows = projectListRows(wb.state.Projects, terms, "empty:recent", ui("empty.recent"), "empty:recent:filter", ui("empty.recent_filter"), "", "",
			func(p ProjectInfo) bool {
				if len(terms) == 0 {
					return true
				}
				var openParts, clientParts []string
				for _, w := range p.OpenWindows {
					openParts = append(openParts, "#"+w.Index+" "+modeSearchTerms(w.Mode))
				}
				for _, m := range p.Clients {
					clientParts = append(clientParts, modeSearchTerms(m))
				}
				openWinTag := ""
				if p.OpenWin != "" {
					openWinTag = "#" + p.OpenWin
				}
				return matchesTerms(terms, pathBasename(p.CWD), p.CWD, p.Meta, openWinTag, strings.Join(openParts, " "), strings.Join(clientParts, " "))
			}, func(p ProjectInfo) ListRow { return renderProjectRow(p, dupNames) })
	case "dirs":
		errMsg := ""
		if wb.state.DirErr != "" {
			errMsg = ui("empty.dirs_error", "error", wb.state.DirErr)
		}
		rows = projectListRows(wb.state.DirEntries, terms, "empty:dirs", ui("empty.dirs"), "empty:dirs:filter", ui("empty.dirs_filter"), "empty:dirs:err", errMsg,
			func(e DirEntryInfo) bool {
				return len(terms) == 0 || (!e.IsParent && matchesTerms(terms, e.Name, e.Path))
			}, renderDirRow)
	case "sessions":
		if !wb.state.SessionsOpen {
			return
		}
		if wb.state.SessionsLoading {
			wb.setRows(section, []ListRow{renderEmptyRow(ui("empty.sessions_loading"), "loading:sess")}, preserveKey)
			return
		}
		rows = projectListRows(wb.state.Sessions, terms, "empty:sess", ui("empty.sessions"), "empty:sess:filter", ui("empty.sessions_filter"), "", "",
			func(s SessionInfo) bool {
				mode := s.Mode
				if mode == "" {
					mode = s.Provider
				}
				return matchesTerms(terms, s.Title, s.Meta, s.SID, s.WinIndex, modeSearchTerms(mode))
			}, renderSessionRow)
	default:
		return
	}
	wb.setRows(section, rows, preserveKey)
}

func (wb *Workbench) ensureVisibleSectionsFresh() {
	if len(wb.dirtySections) == 0 {
		return
	}
	terms := compileQuery(wb.state.FilterQuery)
	for _, sec := range wb.visibleFocusSections() {
		if wb.dirtySections[sec] {
			wb.rebuildSection(sec, terms, "")
		}
	}
}

func (wb *Workbench) rebuildAllRows() {
	terms := compileQuery(wb.state.FilterQuery)
	visible := wb.visibleFocusSections()
	for _, sec := range []string{"running", "tools", "recent", "dirs", "sessions"} {
		if sec == "sessions" && !wb.state.SessionsOpen {
			delete(wb.dirtySections, sec)
			continue
		}
		if slices.Contains(visible, sec) {
			wb.rebuildSection(sec, terms, "")
		} else {
			wb.dirtySections[sec] = true
		}
	}
}

func (wb *Workbench) reduceFocus(kind, section string, delta int) {
	switch kind {
	case "filter":
		wb.state.FocusedArea = "filter"
		wb.state.FilterCursor = len([]rune(wb.state.FilterQuery))
	case "pointer":
		if section != "" {
			wb.state.FocusedArea = section
			if section != "sessions" {
				wb.state.LastSection = section
			}
		}
	case "jump":
		if wb.state.SessionsOpen && (section == "recent" || section == "dirs" || wb.state.IsNarrow) {
			wb.closeSessionsView()
		}
		wb.reduceFocus("section", section, 0)
		return
	case "section":
		if section == "sessions" {
			wb.state.FocusedArea = "sessions"
		} else if slices.Contains(tabOrder, section) {
			wb.state.ActiveTab, wb.state.LastSection = section, section
			if (wb.state.Modal == ModalNone && !wb.state.SessionsOpen) || (!wb.state.IsNarrow && (section == "running" || section == "tools")) {
				wb.state.FocusedArea = section
			}
		}
	case "cycle":
		if wb.state.Modal != ModalNone {
			wb.cycleModalFocus(delta)
			return
		}
		if wb.state.IsNarrow && !wb.state.SessionsOpen {
			cur := max(slices.Index(tabOrder, wb.state.ActiveTab), 0)
			wb.reduceFocus("section", tabOrder[(cur+delta+len(tabOrder))%len(tabOrder)], 0)
			return
		}
		if sections := wb.visibleFocusSections(); len(sections) > 0 {
			target := sections[0]
			if cur := slices.Index(sections, wb.state.FocusedArea); cur >= 0 {
				target = sections[(cur+delta+len(sections))%len(sections)]
			}
			wb.reduceFocus("pointer", target, 0)
			return
		}
	case "fromFilter":
		if wb.state.SessionsOpen {
			wb.state.FocusedArea = "sessions"
		} else if wb.state.IsNarrow {
			wb.state.FocusedArea = wb.state.ActiveTab
		} else {
			wb.ensureVisibleSectionsFresh()
			wb.state.FocusedArea = wb.state.LastSection
			for _, s := range append([]string{wb.state.LastSection}, tabOrder...) {
				if row := wb.state.Lists[s].highlightedRow(); row != nil && row.Selectable {
					wb.state.LastSection, wb.state.FocusedArea = s, s
					return
				}
			}
		}
	}
	wb.ensureVisibleSectionsFresh()
}

func (wb *Workbench) focusInitialList() {
	if wb.state.Modal != ModalNone {
		return
	}
	target := "dirs"
	if len(wb.state.Windows) > 0 {
		target = "running"
	} else if len(wb.state.Projects) > 0 {
		target = "recent"
	}
	wb.reduceFocus("section", target, 0)
}

func (wb *Workbench) visibleFocusSections() []string {
	if wb.state.SessionsOpen {
		if wb.state.IsNarrow {
			return []string{"sessions"}
		}
		return []string{"running", "tools", "sessions"}
	}
	if wb.state.IsNarrow {
		return []string{wb.state.ActiveTab}
	}
	return []string{"running", "tools", "recent", "dirs"}
}

func (wb *Workbench) notify(text, severity string) {
	now := time.Now()
	wb.state.Toast = &ToastState{
		Text:      text,
		Severity:  severity,
		ExpiresAt: now.Add(3 * time.Second),
	}
	if wb.toastTimer != nil {
		wb.toastTimer.Stop()
	}
	wb.toastTimer = time.AfterFunc(3*time.Second, func() {
		select {
		case wb.msgCh <- uiMsg{kind: msgToastExpire}:
		default:
		}
	})
}

func (wb *Workbench) persistDirFile() {
	if wb.state.DirFile == "" {
		return
	}
	tmp := wb.state.DirFile + ".tmp"
	if err := os.WriteFile(tmp, []byte(wb.state.BrowseDir+"\n"), 0o600); err == nil {
		_ = os.Rename(tmp, wb.state.DirFile)
	}
}

func (wb *Workbench) triggerRefreshAsync() {
	wb.refreshGen++
	wb.dirsGen++
	gen, dgen, sdir, incSess, bdir := wb.refreshGen, wb.dirsGen, wb.state.SessionsDir, wb.state.SessionsOpen, wb.state.BrowseDir
	expCopy := make(map[string]bool, len(wb.state.ExpandedDirs))
	for k, v := range wb.state.ExpandedDirs {
		expCopy[k] = v
	}
	go func() {
		var (
			wg          sync.WaitGroup
			snap        Snapshot
			dirResolved string
			dirEntries  []DirEntryInfo
			dirErr      string
		)
		wg.Add(2)
		go func() {
			defer wg.Done()
			snap = fetchSnapshotParallel(wb.ops, sdir, incSess)
		}()
		go func() {
			defer wg.Done()
			dirResolved, dirEntries, dirErr = wb.ops.ListDirs(bdir, expCopy)
		}()
		wg.Wait()
		wb.msgCh <- uiMsg{
			kind:        msgSnapshot,
			gen:         gen,
			dirGen:      dgen,
			snap:        snap,
			dirResolved: dirResolved,
			dirEntries:  dirEntries,
			dirErr:      dirErr,
		}
	}()
}

func (wb *Workbench) scheduleDebouncedRefresh() {
	if wb.debounceTimer != nil {
		wb.debounceTimer.Stop()
	}
	wb.debounceTimer = time.AfterFunc(refreshDebounce, func() {
		select {
		case wb.msgCh <- uiMsg{kind: msgDebounceFire}:
		default:
		}
	})
}

func (wb *Workbench) openSessionsView(dirPath, returnSection string) {
	if dirPath == "" || !isDir(dirPath) {
		wb.notify(ui("notify.dir_missing", "path", dirPath), "warn")
		return
	}
	wb.state.SessionsDir = filepath.Clean(dirPath)
	wb.state.SessionsOpen = true
	wb.state.SessionsLoading = true
	wb.state.Sessions = nil
	wb.state.SessionsReturn = returnSection
	wb.state.FocusedArea = "sessions"
	wb.sessionsGen++
	gen := wb.sessionsGen
	targetDir := wb.state.SessionsDir
	wb.setRows("sessions", []ListRow{renderEmptyRow(ui("empty.sessions_loading"), "loading:sess")}, "")
	go func() {
		items := wb.ops.ListSessions(targetDir, nil)
		wb.msgCh <- uiMsg{kind: msgSessions, gen: gen, sessions: items, sessDir: targetDir}
	}()
}

func (wb *Workbench) closeSessionsView() {
	if !wb.state.SessionsOpen {
		return
	}
	wb.state.SessionsOpen = false
	wb.state.SessionsLoading = false
	wb.state.SessionsDir = ""
	wb.state.Sessions = nil
	wb.sessionsGen++
	target := wb.state.SessionsReturn
	if target == "" || wb.state.Lists[target] == nil {
		target = "recent"
	}
	wb.reduceFocus("section", target, 0)
}

func (wb *Workbench) enterDirectory(path, preserveKey string) {
	if path == "" || !isDir(path) {
		wb.notify(ui("notify.dir_unreachable", "path", path), "warn")
		return
	}
	wb.state.BrowseDir = filepath.Clean(path)
	wb.state.ExpandedDirs = make(map[string]bool)
	wb.persistDirFile()
	if wb.ops.SaveBrowseDir != nil {
		wb.ops.SaveBrowseDir(wb.state.BrowseDir)
	}
	if wb.state.FilterQuery != "" {
		wb.state.FilterQuery = ""
		wb.state.FilterCursor = 0
		wb.rebuildAllRows()
	}
	wb.triggerDirsAsync(preserveKey)
	wb.reduceFocus("section", "dirs", 0)
}

func (wb *Workbench) runActionAsync(errKey string, exitInOnce, closeSess bool, args ...string) {
	if wb.state.ActionBusy {
		return
	}
	wb.state.ActionBusy = true
	prefix := ui(errKey)
	if len(args) == 4 && args[0] == "direct" && args[3] == "" {
		args = args[:3]
	}
	go func() {
		ok, detail := wb.ops.Action(args...)
		wb.msgCh <- uiMsg{
			kind:      msgActionDone,
			ok:        ok,
			detail:    detail,
			errPrefix: prefix,
			exitOnce:  exitInOnce,
			closeSess: closeSess,
		}
	}()
}

func (wb *Workbench) activateRow(row *ListRow) {
	if row == nil || !row.Selectable {
		return
	}
	switch row.Kind {
	case "WIN":
		if row.Win != nil {
			idx := row.Win.Index
			wb.runActionAsync("error.switch_window", true, true, "win", idx)
		}
	case "TOOL":
		if row.Tool != nil {
			if row.Tool.DirectAgent != "" {
				agent := row.Tool.DirectAgent
				sid := row.Tool.DirectSID
				target := wb.state.BrowseDir
				if wb.state.SessionsOpen && wb.state.SessionsDir != "" {
					target = wb.state.SessionsDir
				}
				wb.runActionAsync("error.open_direct", true, false, "direct", agent, target, sid)
			} else {
				name := row.Tool.Name
				wb.runActionAsync("error.open_tool", true, false, "tool", name)
			}
		}
	case "PROJECT":
		if row.Project != nil {
			wb.openSessionsView(row.Project.CWD, "recent")
		}
	case "DIR":
		if row.Dir != nil {
			wb.enterDirectory(row.Dir.Path, "")
		}
	case "SESSION":
		if row.Session != nil {
			s := row.Session
			if s.IsOpen && s.WinIndex != "" {
				idx := s.WinIndex
				wb.runActionAsync("error.switch_window", true, true, "win", idx)
			} else if (s.Provider == "agy" || s.Provider == "codex") && s.SID != "" {
				prov, sdir, sid := s.Provider, s.Dir, s.SID
				wb.runActionAsync("error.open_direct", true, true, "direct", prov, sdir, sid)
			} else if s.Mode == "claude-direct" && s.SID != "" {
				sdir, sid := s.Dir, s.SID
				wb.runActionAsync("error.open_direct", true, true, "direct", "claude", sdir, sid)
			} else if s.SID != "" {
				sdir, sid := s.Dir, s.SID
				wb.runActionAsync("error.resume_session", true, true, "resume", sid, sdir)
			}
		}
	}
}

func (wb *Workbench) resolveNewSessionDir() string {
	if wb.state.SessionsOpen && wb.state.SessionsDir != "" {
		return wb.state.SessionsDir
	}
	if lv := wb.state.Lists[wb.state.FocusedArea]; lv != nil {
		if row := lv.highlightedRow(); row != nil && row.Selectable {
			if row.Kind == "PROJECT" && row.Project != nil && isDir(row.Project.CWD) {
				return row.Project.CWD
			}
			if row.Kind == "WIN" && row.Win != nil && row.Win.Proj != "" && isDir(row.Win.Proj) {
				return row.Win.Proj
			}
			if row.Kind == "DIR" && row.Dir != nil && !row.Dir.IsParent && isDir(row.Dir.Path) {
				return row.Dir.Path
			}
		}
	}
	return wb.state.BrowseDir
}

func (wb *Workbench) resolveSessionsDirectTarget() (string, string) {
	target := wb.state.BrowseDir
	if wb.state.SessionsDir != "" {
		target = wb.state.SessionsDir
	}
	if row := wb.state.Lists["sessions"].highlightedRow(); row != nil && row.Selectable && row.Kind == "SESSION" && row.Session != nil {
		if row.Session.Provider == "" || row.Session.Provider == "claude" {
			return target, row.Session.SID
		}
	}
	return target, ""
}

func (wb *Workbench) resolveDirectTarget() (string, string) {
	if wb.state.SessionsOpen {
		return wb.resolveSessionsDirectTarget()
	}
	if lv := wb.state.Lists[wb.state.FocusedArea]; lv != nil {
		if row := lv.highlightedRow(); row != nil && row.Selectable {
			if row.Kind == "WIN" && row.Win != nil {
				proj := wb.state.BrowseDir
				if row.Win.Proj != "" && isDir(row.Win.Proj) {
					proj = row.Win.Proj
				}
				return proj, row.Win.SID
			}
			if row.Kind == "PROJECT" && row.Project != nil && isDir(row.Project.CWD) {
				return row.Project.CWD, ""
			}
			if row.Kind == "DIR" && row.Dir != nil && !row.Dir.IsParent && isDir(row.Dir.Path) {
				return row.Dir.Path, ""
			}
		}
	}
	return wb.state.BrowseDir, ""
}

func (wb *Workbench) openDirectModal(targetDir, resumeSID string) {
	if targetDir == "" || !isDir(targetDir) {
		wb.notify(ui("notify.dir_missing", "path", targetDir), "warn")
		return
	}
	wb.state.Modal = ModalDirect
	wb.state.Direct = DirectModalState{
		TargetDir: targetDir,
		ResumeSID: resumeSID,
		FocusIdx:  0,
		List:      ListViewState{Index: -1, LastClickIndex: -1},
	}
	wb.directGen++
	gen := wb.directGen
	if wb.ops.ListDirectSessions != nil {
		go func() {
			items := wb.ops.ListDirectSessions(targetDir)
			wb.msgCh <- uiMsg{kind: msgDirectSessions, gen: gen, directSess: items}
		}()
	}
}

func (wb *Workbench) openMkdirModal() {
	wb.state.Modal = ModalMkdir
	wb.state.Mkdir = MkdirModalState{
		ParentDir: wb.state.BrowseDir,
		FocusIdx:  0,
	}
}

func (wb *Workbench) openConfirmKillWindow(idx, title string, isTool bool) {
	titleKey := "confirm.kill_session_title"
	detailKey := "confirm.kill_session_detail"
	if isTool {
		titleKey = "confirm.kill_tool_title"
		detailKey = "confirm.kill_tool_detail"
	}
	wb.state.Modal = ModalConfirm
	wb.state.Confirm = ConfirmModalState{
		Title:        ui(titleKey),
		Target:       ui("confirm.kill_target", "index", idx, "title", title),
		Detail:       ui(detailKey),
		ConfirmLabel: ui("confirm.kill_label"),
		FocusIdx:     0, // Cancel focused by default.
		ActionKind:   "kill",
		WindowIndex:  idx,
		WindowTitle:  title,
	}
}

func (wb *Workbench) openConfirmRmdir(entry DirEntryInfo) {
	wb.state.Modal = ModalConfirm
	wb.state.Confirm = ConfirmModalState{
		Title:        ui("confirm.rmdir_title"),
		Target:       shortPath(entry.Path, wb.home),
		Detail:       ui("confirm.rmdir_detail"),
		ConfirmLabel: ui("confirm.rmdir_label"),
		FocusIdx:     0,
		ActionKind:   "rmdir",
		DirPath:      entry.Path,
		DirName:      entry.Name,
	}
}

func hasWindowIndexGap(windows []WindowInfo) bool {
	nums := make([]int, 0, len(windows))
	for _, w := range windows {
		n, err := strconv.Atoi(w.Index)
		if err == nil && n >= 1 {
			nums = append(nums, n)
		}
	}
	sort.Ints(nums)
	for pos, n := range nums {
		if n != pos+1 {
			return true
		}
	}
	return false
}

func (wb *Workbench) actionCompact() {
	if !hasWindowIndexGap(wb.state.Windows) {
		wb.notify(ui("notify.compact_noop"), "info")
		return
	}
	if wb.state.ActionBusy {
		return
	}
	wb.state.ActionBusy = true
	go func() {
		ok, errStr := wb.ops.Action("compact")
		wb.msgCh <- uiMsg{kind: msgCompactDone, ok: ok, detail: errStr}
	}()
}

func (wb *Workbench) actionCloseOrRemove() {
	lv := wb.state.Lists[wb.state.FocusedArea]
	if lv == nil {
		return
	}
	row := lv.highlightedRow()
	if row == nil || !row.Selectable {
		return
	}
	switch row.Kind {
	case "WIN":
		if row.Win != nil {
			wb.openConfirmKillWindow(row.Win.Index, row.Win.Title, row.Win.Tool != "")
		}
	case "TOOL":
		if row.Tool != nil && row.Tool.OpenWin != "" {
			wb.openConfirmKillWindow(row.Tool.OpenWin, row.Tool.Label, true)
		}
	case "SESSION":
		if row.Session != nil && row.Session.IsOpen && row.Session.WinIndex != "" {
			wb.openConfirmKillWindow(row.Session.WinIndex, row.Session.Title, false)
		}
	case "DIR":
		if row.Dir != nil && !row.Dir.IsParent {
			wb.openConfirmRmdir(*row.Dir)
		}
	}
}

func (wb *Workbench) setDirExpanded(path string, expand bool) {
	norm := filepath.Clean(path)
	if expand {
		wb.state.ExpandedDirs[norm] = true
	} else {
		prefix := norm + string(os.PathSeparator)
		for p := range wb.state.ExpandedDirs {
			if p == norm || strings.HasPrefix(p, prefix) {
				delete(wb.state.ExpandedDirs, p)
			}
		}
	}
	wb.triggerDirsAsync("dir:" + norm)
}

func (wb *Workbench) isDirListFocused() bool {
	return wb.state.Modal == ModalNone && !wb.state.SessionsOpen && wb.state.FocusedArea == "dirs"
}

func (wb *Workbench) actionDir(key KeyCode) {
	if !wb.isDirListFocused() {
		return
	}
	lv := wb.state.Lists["dirs"]
	row := lv.highlightedRow()
	if row == nil || !row.Selectable || row.Kind != "DIR" || row.Dir == nil || row.Dir.IsParent {
		if key == KeyLeft {
			wb.actionGoParent()
		}
		return
	}
	dir := row.Dir
	switch key {
	case KeyLeft:
		if dir.Expanded {
			wb.setDirExpanded(dir.Path, false)
			return
		}
		if dir.Depth > 0 {
			parentKey := "dir:" + filepath.Dir(dir.Path)
			for i, parent := range lv.Rows {
				if parent.Selectable && parent.Key == parentKey {
					lv.Index = i
					lv.clampScroll(wb.listVisibleHeight("dirs"))
					return
				}
			}
		}
		wb.actionGoParent()
	case KeyRight, KeyRune:
		if dir.HasChildren {
			if key == KeyRight && dir.Expanded {
				lv.moveSelection(1, wb.listVisibleHeight("dirs"))
			} else {
				wb.setDirExpanded(dir.Path, !dir.Expanded)
			}
		}
	}
}

func (wb *Workbench) actionGoParent() {
	if !wb.isDirListFocused() || wb.state.BrowseDir == "/" {
		return
	}
	prev := wb.state.BrowseDir
	parent := filepath.Dir(wb.state.BrowseDir)
	wb.enterDirectory(parent, "dir:"+prev)
}

func (wb *Workbench) actionUnwind() {
	if wb.state.Modal != ModalNone {
		wb.state.Modal = ModalNone
		return
	}
	if wb.state.FocusedArea == "filter" || wb.state.FilterQuery != "" {
		if wb.state.FilterQuery != "" {
			wb.state.FilterQuery = ""
			wb.state.FilterCursor = 0
			wb.rebuildAllRows()
		}
		if wb.state.FocusedArea == "filter" {
			wb.reduceFocus("fromFilter", "", 0)
		}
		return
	}
	if wb.state.SessionsOpen {
		wb.closeSessionsView()
		return
	}
	if wb.state.Mode == "once" {
		wb.persistDirFile()
		wb.exiting = true
		wb.exitCode = 0
		return
	}
	wb.runActionAsync("error.detach", false, false, "detach")
}

func (wb *Workbench) handleMsg(m uiMsg) {
	switch m.kind {
	case msgSnapshot:
		if m.gen != wb.refreshGen {
			return
		}
		wb.state.Windows = m.snap.Windows
		wb.state.Projects = m.snap.Projects
		wb.state.Tools = m.snap.Tools
		if m.snap.HasSessions && wb.state.SessionsOpen && m.snap.SessionsDir == wb.state.SessionsDir {
			wb.state.Sessions = m.snap.Sessions
			wb.state.SessionsLoading = false
		}
		if m.dirGen == wb.dirsGen {
			wb.applyDirs(m.dirResolved, m.dirEntries, m.dirErr)
		}
		wb.rebuildAllRows()
		if !wb.didInitialFocus {
			wb.didInitialFocus = true
			wb.focusInitialList()
		}
	case msgDirs:
		if m.dirGen != wb.dirsGen {
			return
		}
		wb.applyDirs(m.dirResolved, m.dirEntries, m.dirErr)
		if slices.Contains(wb.visibleFocusSections(), "dirs") {
			wb.rebuildSection("dirs", compileQuery(wb.state.FilterQuery), m.dirPreserveKey)
		} else {
			wb.dirtySections["dirs"] = true
		}
	case msgSessions:
		if m.gen != wb.sessionsGen || !wb.state.SessionsOpen || m.sessDir != wb.state.SessionsDir {
			return
		}
		wb.state.Sessions = m.sessions
		wb.state.SessionsLoading = false
		wb.rebuildSection("sessions", compileQuery(wb.state.FilterQuery), "")
	case msgDirectSessions:
		if m.gen != wb.directGen || wb.state.Modal != ModalDirect {
			return
		}
		list := &wb.state.Direct.List
		list.Rows = make([]ListRow, 0, len(m.directSess))
		for _, session := range m.directSess {
			list.Rows = append(list.Rows, renderDirectSessionRow(session))
		}
		list.Index = min(0, len(list.Rows)-1)
	case msgActionDone:
		wb.state.ActionBusy = false
		if !m.ok && m.detail != "" {
			wb.notify(ui("notify.action_failed", "prefix", m.errPrefix, "error", m.detail), "error")
		}
		if m.exitOnce && wb.state.Mode == "once" {
			wb.persistDirFile()
			wb.exiting = true
			wb.exitCode = 0
			return
		}
		if m.closeSess && wb.state.SessionsOpen {
			wb.closeSessionsView()
		}
		wb.triggerRefreshAsync()
	case msgMkdirDone:
		if m.ok {
			wb.notify(ui("notify.mkdir_done", "name", m.name), "info")
			wb.triggerDirsAsync("dir:" + m.detail)
		} else {
			wb.notify(m.detail, "error")
		}
	case msgRmdirDone:
		if m.ok {
			wb.notify(ui("notify.rmdir_done", "name", m.name), "info")
		} else {
			wb.notify(ui("notify.rmdir_failed", "name", m.name, "detail", m.detail), "error")
		}
		wb.triggerDirsAsync("")
	case msgKillDone:
		wb.state.ActionBusy = false
		if m.ok {
			wb.notify(ui("notify.kill_done", "index", m.winIdx, "title", m.winTitle), "info")
		} else {
			detail := m.detail
			if detail == "" {
				detail = m.winIdx
			}
			wb.notify(ui("notify.kill_failed", "detail", detail), "error")
		}
		wb.triggerRefreshAsync()
	case msgCompactDone:
		wb.state.ActionBusy = false
		if m.ok {
			wb.notify(ui("notify.compact_done"), "info")
		} else if m.detail != "" {
			wb.notify(ui("notify.action_failed", "prefix", ui("error.compact_windows"), "error", m.detail), "error")
		}
		wb.triggerRefreshAsync()
	case msgRefreshTrigger:
		wb.scheduleDebouncedRefresh()
	case msgDebounceFire:
		wb.triggerRefreshAsync()
	case msgToastExpire:
		if wb.state.Toast != nil && !time.Now().Before(wb.state.Toast.ExpiresAt) {
			wb.state.Toast = nil
		}
	}
}

func (wb *Workbench) handleEvent(ev TermEvent) {
	switch ev.Kind {
	case EvResize:
		wb.setSize(ev.W, ev.H)
	case EvSignal:
		sigNum := 15
		if s, ok := ev.Sig.(syscall.Signal); ok {
			sigNum = int(s)
		}
		wb.persistDirFile()
		wb.exiting = true
		wb.exitCode = 128 + sigNum
	case EvEOF:
		wb.persistDirFile()
		wb.exiting = true
		wb.exitCode = 0
	case EvPaste:
		wb.handlePaste(ev.Text)
	case EvKey:
		wb.handleKey(ev)
	case EvMouse:
		wb.handleMouse(ev)
	}
}

func (wb *Workbench) directHistoryViewHeight() int {
	if wb.lastRender.ListHeight != nil {
		if h := wb.lastRender.ListHeight["direct-history"]; h > 0 {
			return h
		}
	}
	return 8
}

func editTextInput(value string, cursor int, ev TermEvent) (string, int, bool) {
	runes := []rune(value)
	if cursor < 0 {
		cursor = 0
	}
	if cursor > len(runes) {
		cursor = len(runes)
	}
	switch ev.Key {
	case KeyRune:
		if ev.Rune >= 32 && ev.Rune != 127 {
			next := make([]rune, 0, len(runes)+1)
			next = append(next, runes[:cursor]...)
			next = append(next, ev.Rune)
			next = append(next, runes[cursor:]...)
			return string(next), cursor + 1, true
		}
	case KeyBackspace:
		if cursor > 0 {
			next := append(runes[:cursor-1], runes[cursor:]...)
			return string(next), cursor - 1, true
		}
		return value, cursor, true
	case KeyDelete:
		if cursor < len(runes) {
			next := append(runes[:cursor], runes[cursor+1:]...)
			return string(next), cursor, true
		}
		return value, cursor, true
	case KeyLeft:
		if cursor > 0 {
			return value, cursor - 1, true
		}
		return value, cursor, true
	case KeyRight:
		if cursor < len(runes) {
			return value, cursor + 1, true
		}
		return value, cursor, true
	case KeyHome, KeyCtrlA:
		return value, 0, true
	case KeyEnd, KeyCtrlE:
		return value, len(runes), true
	case KeyCtrlU:
		if cursor > 0 {
			return string(runes[cursor:]), 0, true
		}
		return value, cursor, true
	case KeyCtrlK:
		return string(runes[:cursor]), cursor, true
	case KeyCtrlW:
		if cursor > 0 {
			i := cursor
			for i > 0 && runes[i-1] == ' ' {
				i--
			}
			for i > 0 && runes[i-1] != ' ' {
				i--
			}
			next := append(runes[:i], runes[cursor:]...)
			return string(next), i, true
		}
		return value, cursor, true
	}
	return value, cursor, false
}

func insertRunesAt(value, insert string, cursor int) (string, int) {
	runes, ins := []rune(value), []rune(insert)
	if cursor < 0 || cursor > len(runes) {
		cursor = len(runes)
	}
	next := make([]rune, 0, len(runes)+len(ins))
	next = append(append(append(next, runes[:cursor]...), ins...), runes[cursor:]...)
	return string(next), cursor + len(ins)
}

func (wb *Workbench) handlePaste(text string) {
	clean := strings.ReplaceAll(strings.ReplaceAll(text, "\r", ""), "\n", " ")
	if clean == "" {
		return
	}
	if wb.state.Modal == ModalMkdir && wb.state.Mkdir.FocusIdx == 0 {
		wb.state.Mkdir.Input, wb.state.Mkdir.Cursor = insertRunesAt(wb.state.Mkdir.Input, clean, wb.state.Mkdir.Cursor)
		wb.state.Mkdir.Error = ""
	} else if wb.state.Modal == ModalNone && wb.state.FocusedArea == "filter" {
		wb.state.FilterQuery, wb.state.FilterCursor = insertRunesAt(wb.state.FilterQuery, clean, wb.state.FilterCursor)
		wb.rebuildAllRows()
	}
}

func (wb *Workbench) handleKey(ev TermEvent) {
	if ev.Key == KeyCtrlQ {
		return // Swallow Ctrl+Q to protect persistent menu.
	}
	if wb.state.Modal != ModalNone {
		wb.handleModalKey(ev)
		return
	}
	if ev.Key == KeyEsc {
		wb.actionUnwind()
		return
	}
	if ev.Key == KeyTab {
		wb.reduceFocus("cycle", "", 1)
		return
	}
	if ev.Key == KeyShiftTab {
		wb.reduceFocus("cycle", "", -1)
		return
	}
	if wb.state.FocusedArea == "filter" {
		if ev.Key == KeyEnter || ev.Key == KeyDown {
			wb.reduceFocus("fromFilter", "", 0)
			return
		}
		prev := wb.state.FilterQuery
		next, cur, handled := editTextInput(wb.state.FilterQuery, wb.state.FilterCursor, ev)
		if handled {
			wb.state.FilterQuery = next
			wb.state.FilterCursor = cur
			if next != prev {
				wb.rebuildAllRows()
			}
		}
		return
	}

	// List & global shortcuts when filter is not focused.
	lv := wb.state.Lists[wb.state.FocusedArea]
	vh := wb.listVisibleHeight(wb.state.FocusedArea)
	switch ev.Key {
	case KeyDown:
		lv.moveSelection(1, vh)
		return
	case KeyUp:
		lv.moveSelection(-1, vh)
		return
	case KeyPgDn:
		step := vh - 1
		if step < 1 {
			step = 1
		}
		lv.moveSelection(step, vh)
		return
	case KeyPgUp:
		step := vh - 1
		if step < 1 {
			step = 1
		}
		lv.moveSelection(-step, vh)
		return
	case KeyHome:
		lv.moveSelection(-len(lv.Rows), vh)
		return
	case KeyEnd:
		lv.moveSelection(len(lv.Rows), vh)
		return
	case KeyEnter:
		if lv != nil {
			wb.activateRow(lv.highlightedRow())
		}
		return
	case KeyRight, KeyLeft:
		wb.actionDir(ev.Key)
		return
	case KeyBackspace:
		wb.actionGoParent()
		return
	case KeyCtrlR:
		wb.triggerRefreshAsync()
		return
	case KeyCtrlX:
		wb.actionCloseOrRemove()
		return
	case KeyRune:
		switch ev.Rune {
		case 'j':
			lv.moveSelection(1, vh)
		case 'k':
			lv.moveSelection(-1, vh)
		case '/':
			wb.reduceFocus("filter", "", 0)
		case '1':
			wb.reduceFocus("jump", "running", 0)
		case '2':
			wb.reduceFocus("jump", "recent", 0)
		case '3':
			wb.reduceFocus("jump", "dirs", 0)
		case '4':
			wb.reduceFocus("jump", "tools", 0)
		case 'n':
			target := wb.resolveNewSessionDir()
			wb.runActionAsync("error.new_session", true, true, "new", target)
		case 'm':
			wb.openMkdirModal()
		case 'd':
			dir, sid := wb.resolveDirectTarget()
			wb.openDirectModal(dir, sid)
		case 's':
			wb.runActionAsync("error.open_shell", true, true, "shell")
		case 'c':
			wb.actionCompact()
		case 'r':
			wb.triggerRefreshAsync()
		case 'x':
			wb.actionCloseOrRemove()
		case 'l':
			wb.actionDir(KeyRight)
		case 'h':
			wb.actionDir(KeyLeft)
		case ' ':
			wb.actionDir(KeyRune)
		case '~':
			if wb.isDirListFocused() {
				wb.enterDirectory(wb.home, "")
			}
		}
	}
}

func (wb *Workbench) cycleModalFocus(delta int) {
	switch wb.state.Modal {
	case ModalConfirm:
		wb.state.Confirm.FocusIdx = (wb.state.Confirm.FocusIdx + delta + 2) % 2
	case ModalMkdir:
		wb.state.Mkdir.FocusIdx = (wb.state.Mkdir.FocusIdx + delta + 3) % 3
	case ModalDirect:
		order := []int{0, 1, 2, 3, 4, 5, 6}
		if len(wb.state.Direct.List.Rows) == 0 {
			order[5] = 6
			order = order[:6]
		}
		cur := 0
		for i, id := range order {
			if id == wb.state.Direct.FocusIdx {
				cur = i
				break
			}
		}
		wb.state.Direct.FocusIdx = order[(cur+delta+len(order))%len(order)]
	}
}

func (wb *Workbench) submitConfirmModal() {
	cfg := wb.state.Confirm
	wb.state.Modal = ModalNone
	if cfg.ActionKind == "kill" {
		if wb.state.ActionBusy {
			return
		}
		wb.state.ActionBusy = true
		idx, title := cfg.WindowIndex, cfg.WindowTitle
		go func() {
			ok, detail := wb.ops.Action("killwin", idx)
			wb.msgCh <- uiMsg{kind: msgKillDone, ok: ok, detail: detail, winIdx: idx, winTitle: title}
		}()
	} else if cfg.ActionKind == "rmdir" {
		dirPath, dirName := cfg.DirPath, cfg.DirName
		go func() {
			ok, detail := wb.ops.Rmdir(dirPath)
			wb.msgCh <- uiMsg{kind: msgRmdirDone, ok: ok, detail: detail, name: dirName}
		}()
	}
}

func (wb *Workbench) submitMkdirModal() {
	name := wb.state.Mkdir.Input
	if errMsg := validateDirname(name); errMsg != "" {
		wb.state.Mkdir.Error = errMsg
		wb.state.Mkdir.FocusIdx = 0
		return
	}
	parent := wb.state.Mkdir.ParentDir
	wb.state.Modal = ModalNone
	go func() {
		ok, detail := wb.ops.Mkdir(parent, name)
		wb.msgCh <- uiMsg{kind: msgMkdirDone, ok: ok, detail: detail, name: name}
	}()
}

func (wb *Workbench) pickDirectChoice(agent, sid string) {
	targetDir := wb.state.Direct.TargetDir
	wb.state.Modal = ModalNone
	wb.runActionAsync("error.open_direct", true, true, "direct", agent, targetDir, sid)
}

func (wb *Workbench) pickDirectDescriptor(c directPickerChoice) {
	sid := c.SID
	if c.UsesResumeSID {
		sid = wb.state.Direct.ResumeSID
	}
	wb.pickDirectChoice(c.Agent, sid)
}

func (wb *Workbench) handleModalKey(ev TermEvent) {
	if ev.Key == KeyEsc {
		wb.state.Modal = ModalNone
		return
	}
	if ev.Key == KeyTab {
		wb.cycleModalFocus(1)
		return
	}
	if ev.Key == KeyShiftTab {
		wb.cycleModalFocus(-1)
		return
	}
	switch wb.state.Modal {
	case ModalConfirm:
		switch ev.Key {
		case KeyLeft, KeyRight:
			wb.cycleModalFocus(1)
		case KeyEnter:
			if wb.state.Confirm.FocusIdx == 1 {
				wb.submitConfirmModal()
			} else {
				wb.state.Modal = ModalNone
			}
		case KeyRune:
			switch ev.Rune {
			case 'y', 'Y':
				wb.submitConfirmModal()
			case 'n', 'N':
				wb.state.Modal = ModalNone
			}
		}
	case ModalMkdir:
		if ev.Key == KeyEnter {
			if wb.state.Mkdir.FocusIdx == 1 {
				wb.state.Modal = ModalNone
			} else {
				wb.submitMkdirModal()
			}
			return
		}
		if wb.state.Mkdir.FocusIdx == 0 {
			prev := wb.state.Mkdir.Input
			next, cur, handled := editTextInput(wb.state.Mkdir.Input, wb.state.Mkdir.Cursor, ev)
			if handled {
				wb.state.Mkdir.Input = next
				wb.state.Mkdir.Cursor = cur
				if next != prev {
					wb.state.Mkdir.Error = ""
				}
			}
		} else if ev.Key == KeyLeft || ev.Key == KeyRight {
			wb.cycleModalFocus(1)
		}
	case ModalDirect:
		if ev.Key == KeyRune {
			for _, ch := range directPickerChoices {
				if ev.Rune == ch.Hotkey {
					wb.pickDirectDescriptor(ch)
					return
				}
			}
		}
		if wb.state.Direct.FocusIdx == len(directPickerChoices) {
			dh := wb.directHistoryViewHeight()
			if ev.Key == KeyDown || (ev.Key == KeyRune && ev.Rune == 'j') {
				wb.state.Direct.List.moveSelection(1, dh)
				return
			}
			if ev.Key == KeyUp || (ev.Key == KeyRune && ev.Rune == 'k') {
				wb.state.Direct.List.moveSelection(-1, dh)
				return
			}
			if ev.Key == KeyEnter {
				if row := wb.state.Direct.List.highlightedRow(); row != nil && row.DirectSess != nil {
					wb.pickDirectChoice(row.DirectSess.Agent, row.DirectSess.SID)
				}
				return
			}
		}
		if ev.Key == KeyDown || (ev.Key == KeyRune && ev.Rune == 'j') {
			wb.cycleModalFocus(1)
			return
		}
		if ev.Key == KeyUp || (ev.Key == KeyRune && ev.Rune == 'k') {
			wb.cycleModalFocus(-1)
			return
		}
		if ev.Key == KeyEnter {
			idx := wb.state.Direct.FocusIdx
			if idx >= 0 && idx < len(directPickerChoices) {
				wb.pickDirectDescriptor(directPickerChoices[idx])
			} else if idx == len(directPickerChoices)+1 {
				wb.state.Modal = ModalNone
			}
		}
	}
}

func (wb *Workbench) handleMouse(ev TermEvent) {
	if ev.Mouse == MouseRelease {
		return
	}
	if ev.Mouse == MouseWheelUp || ev.Mouse == MouseWheelDown {
		if ev.Ctrl || ev.Shift {
			return
		}
		delta := 1
		if ev.Mouse == MouseWheelUp {
			delta = -1
		}
		if wb.state.Modal == ModalDirect && len(wb.state.Direct.List.Rows) > 0 {
			wb.state.Direct.FocusIdx = 5
			wb.state.Direct.List.LastClickIndex = -1
			wb.state.Direct.List.moveSelection(delta, wb.directHistoryViewHeight())
			return
		}
		if wb.state.Modal != ModalNone {
			return
		}
		target := wb.wheelTargetSection(ev.X, ev.Y)
		if target == "" {
			return
		}
		lv := wb.state.Lists[target]
		lv.LastClickIndex = -1
		wb.reduceFocus("pointer", target, 0)
		lv.moveSelection(delta, wb.listVisibleHeight(target))
		return
	}
	if ev.Mouse != MousePress {
		return
	}
	for _, h := range wb.lastRender.Hits {
		if ev.X >= h.X0 && ev.X < h.X1 && ev.Y >= h.Y0 && ev.Y < h.Y1 {
			wb.handleHitClick(h)
			return
		}
	}
}

func (wb *Workbench) wheelTargetSection(x, y int) string {
	for sec, rect := range wb.lastRender.ListRects {
		if x >= rect[0] && x < rect[2] && y >= rect[1] && y < rect[3] {
			return sec
		}
	}
	visible := wb.visibleFocusSections()
	if len(visible) == 0 {
		return ""
	}
	if slices.Contains(visible, wb.state.FocusedArea) {
		return wb.state.FocusedArea
	}
	if wb.state.SessionsOpen {
		return "sessions"
	}
	if !wb.state.IsNarrow && slices.Contains(visible, wb.state.LastSection) {
		return wb.state.LastSection
	}
	return visible[0]
}

func (wb *Workbench) handleHitClick(h HitRect) {
	switch h.Kind {
	case HitFilter:
		wb.reduceFocus("filter", "", 0)
	case HitButton:
		switch h.ID {
		case "btn-shell":
			wb.runActionAsync("error.open_shell", true, true, "shell")
		case "btn-compact":
			wb.actionCompact()
		case "tab-running", "tab-recent", "tab-dirs", "tab-tools":
			wb.reduceFocus("section", strings.TrimPrefix(h.ID, "tab-"), 0)
		case "btn-mkdir":
			wb.openMkdirModal()
		case "btn-new", "btn-sess-new":
			target := wb.state.BrowseDir
			if h.ID == "btn-sess-new" && wb.state.SessionsDir != "" {
				target = wb.state.SessionsDir
			}
			wb.runActionAsync("error.new_session", true, true, "new", target)
		case "btn-history":
			wb.openSessionsView(wb.state.BrowseDir, "dirs")
		case "btn-direct":
			wb.openDirectModal(wb.state.BrowseDir, "")
		case "btn-home":
			wb.enterDirectory(wb.home, "")
		case "btn-root":
			wb.enterDirectory("/", "")
		case "btn-back":
			wb.closeSessionsView()
		case "btn-sess-direct":
			target, sid := wb.resolveSessionsDirectTarget()
			wb.openDirectModal(target, sid)
		}
	case HitListRow:
		lv := wb.state.Lists[h.Section]
		if lv == nil || h.RowIdx < 0 || h.RowIdx >= len(lv.Rows) {
			return
		}
		now := time.Now()
		wasFocused := wb.state.FocusedArea == h.Section
		wasHighlighted := lv.Index == h.RowIdx
		isDouble := lv.LastClickIndex == h.RowIdx && now.Sub(lv.LastClickTime) <= doubleClickWindow

		wb.reduceFocus("pointer", h.Section, 0)
		if lv.Rows[h.RowIdx].Selectable {
			lv.Index = h.RowIdx
			lv.clampScroll(wb.listVisibleHeight(h.Section))
		}
		lv.LastClickIndex = h.RowIdx
		lv.LastClickTime = now

		if (wasFocused && wasHighlighted) || isDouble {
			if lv.Rows[h.RowIdx].Selectable {
				lv.LastClickIndex = -1
				wb.activateRow(&lv.Rows[h.RowIdx])
			}
		}
	case HitModalInput:
		if wb.state.Modal == ModalMkdir {
			wb.state.Mkdir.FocusIdx = 0
		}
	case HitModalButton:
		wb.handleModalButtonClick(h.ID)
	case HitModalListRow:
		if wb.state.Modal != ModalDirect {
			return
		}
		lv := &wb.state.Direct.List
		if h.RowIdx < 0 || h.RowIdx >= len(lv.Rows) {
			return
		}
		now := time.Now()
		wasFocused := wb.state.Direct.FocusIdx == 5
		wasHighlighted := lv.Index == h.RowIdx
		isDouble := lv.LastClickIndex == h.RowIdx && now.Sub(lv.LastClickTime) <= doubleClickWindow
		wb.state.Direct.FocusIdx = 5
		lv.Index = h.RowIdx
		lv.LastClickIndex = h.RowIdx
		lv.LastClickTime = now
		if (wasFocused && wasHighlighted) || isDouble {
			if row := lv.highlightedRow(); row != nil && row.DirectSess != nil {
				lv.LastClickIndex = -1
				wb.pickDirectChoice(row.DirectSess.Agent, row.DirectSess.SID)
			}
		}
	}
}

func (wb *Workbench) handleModalButtonClick(id string) {
	switch id {
	case "modal-cancel", "direct-cancel":
		wb.state.Modal = ModalNone
	case "modal-confirm":
		wb.submitConfirmModal()
	case "modal-create":
		wb.submitMkdirModal()
	default:
		for _, ch := range directPickerChoices {
			if id == ch.HitID {
				wb.pickDirectDescriptor(ch)
				return
			}
		}
	}
}

func (wb *Workbench) render(term *Terminal) {
	out := renderFrame(wb.state, wb.width, wb.height)
	wb.lastRender = out
	term.Flush(out.Lines, out.CursorX, out.CursorY, out.ShowCursor)
}

func (wb *Workbench) runLoop(term *Terminal, enableSocket bool) int {
	w, h := term.Size()
	wb.setSize(w, h)

	if enableSocket && wb.state.Mode == "loop" {
		srv := NewRefreshSocketServer(func() {
			select {
			case wb.msgCh <- uiMsg{kind: msgRefreshTrigger}:
			default:
			}
		}, "")
		if sockPath, err := srv.Start(); err != nil {
			wb.notify(ui("notify.refresh_listener_failed", "error", err.Error()), "warn")
		} else {
			wb.sockSrv = srv
			go func() {
				if wb.ops.PublishSocket != nil && !wb.ops.PublishSocket(sockPath) {
					// Best effort.
				}
			}()
		}
	}
	var syncTimer *time.Timer
	defer func() {
		if syncTimer != nil {
			syncTimer.Stop()
		}
		if wb.debounceTimer != nil {
			wb.debounceTimer.Stop()
		}
		if wb.toastTimer != nil {
			wb.toastTimer.Stop()
		}
		if wb.sockSrv != nil {
			if wb.ops.UnpublishSocket != nil {
				wb.ops.UnpublishSocket()
			}
			wb.sockSrv.Stop()
			wb.sockSrv = nil
		}
		wb.persistDirFile()
	}()

	// Fetch windows, recent projects, tools, and directories all in parallel right away.
	wb.triggerRefreshAsync()

	// Wait briefly (up to 35ms; parallel fetch normally finishes in ~8-12ms) so Frame 1
	// paints with all 4 panes populated and zero wasted duplicate directory scan.
	initWait := time.NewTimer(35 * time.Millisecond)
	select {
	case m := <-wb.msgCh:
		initWait.Stop()
		wb.handleMsg(m)
	case <-initWait.C:
		wb.rebuildAllRows()
	}

	wb.render(term)

	// Defer window-name sync until after Frame 1 is on screen so it never contends with open.
	if wb.ops.SyncNames != nil {
		syncTimer = time.AfterFunc(120*time.Millisecond, wb.ops.SyncNames)
	}

	evCh := term.events
	consume := func(ev TermEvent, ok bool) {
		if !ok {
			wb.exiting = true
			return
		}
		if ev.Kind == EvResize {
			term.ForceFullRepaint()
		}
		wb.handleEvent(ev)
	}
	for !wb.exiting {
		select {
		case ev, ok := <-evCh:
			consume(ev, ok)
		case m := <-wb.msgCh:
			wb.handleMsg(m)
		}
		for !wb.exiting {
			select {
			case ev, ok := <-evCh:
				consume(ev, ok)
			case m := <-wb.msgCh:
				wb.handleMsg(m)
			default:
				goto paint
			}
		}
	paint:
		if !wb.exiting {
			wb.render(term)
		}
	}
	return wb.exitCode
}

func runInteractiveTUI(ctx *SelectContext, mode, startDir, dirFile string) int {
	_ = os.Unsetenv("COLUMNS")
	_ = os.Unsetenv("LINES")
	if startDir == "" {
		startDir = loadLastBrowseDir(ctx.Home, ctx.StateDir)
	}
	term, err := OpenTerminal()
	if err != nil {
		fmt.Fprintf(os.Stderr, "claude-select: %v\n", err)
		return 1
	}
	defer term.Close()

	resolver := newTitleResolver(ctx.ClaudeDir)
	ops := newDefaultBackendOps(ctx, resolver)
	wb := newWorkbench(mode, startDir, dirFile, ctx.Home, ops)
	return wb.runLoop(term, mode == "loop")
}
