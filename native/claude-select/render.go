// Row builders and full-screen truecolor ANSI composer for claude-select.
package main

import (
	"path/filepath"
	"strconv"
	"strings"
)

type HitKind int

const (
	HitNone HitKind = iota
	HitButton
	HitFilter
	HitListRow
	HitModalButton
	HitModalInput
	HitModalListRow
)

type HitRect struct {
	X0, Y0, X1, Y1 int
	Kind           HitKind
	ID             string
	Section        string
	RowIdx         int
}

type RenderOutput struct {
	Lines      []string
	Hits       []HitRect
	ListRects  map[string][4]int
	ListHeight map[string]int
	CursorX    int
	CursorY    int
	ShowCursor bool
}

// GitHub-dark truecolor palette matching tui_styles.py.
const (
	colFrameBG         = "#11151c"
	colFrameBorder     = "#30394a"
	colHeaderBG        = "#141922"
	colDivider         = "#262e3d"
	colBrandFG         = "#f0f6fc"
	colTextFG          = "#e6edf3"
	colRunPillBG       = "#182a20"
	colRunPillFG       = "#3fb950"
	colRunPillIdleBG   = "#1d222c"
	colRunPillIdleFG   = "#7d8590"
	colBellPillBG      = "#3b1c20"
	colBellPillFG      = "#ff7b72"
	colShellBtnBG      = "#1b2838"
	colShellBtnFG      = "#79c0ff"
	colFilterBG        = "#1a212e"
	colFilterFocusBG   = "#20314b"
	colFilterHintFG    = "#6e7681"
	colPaneTitleFG     = "#8b949e"
	colPaneTitleFocus  = "#79c0ff"
	colPaneHintFG      = "#596370"
	colDirPathFG       = "#7d8590"
	colTabBarBG        = "#151820"
	colTabBarBorder    = "#262c36"
	colTabActiveBG     = "#1f3352"
	colTabActiveFG     = "#f0f6fc"
	colTabBellFG       = "#ff7b72"
	colTabBellActiveBG = "#472025"
	colTabBellActiveFG = "#ffdcd7"
	colNarrowBG        = "#111419"
	colNarrowHeaderBG  = "#181c23"
	colNarrowPaneBG    = "#15171c"
	colNarrowPaneHdrBG = "#1b1e25"
	colNarrowBorder    = "#2d3340"
	colNarrowFocusBdr  = "#5b9cf6"
	colRowFocusBG      = "#1e314d"
	colRowFocusAccent  = "#58a6ff"
	colRowUnfocusBG    = "#18202d"
	colRowUnfocusAcc   = "#41587a"
	colRowBellBG       = "#2a171c"
	colRowBellAcc      = "#f85149"
	colRowBellFocusBG  = "#4b1f24"
	colRowBellFocusAcc = "#ff7b72"
	colBtnBG           = "#1b212d"
	colBtnFG           = "#b1bac4"
	colBtnMkdirBG      = "#1f4730"
	colBtnMkdirFG      = "#aff5b4"
	colBtnNewBG        = "#1b2c3d"
	colBtnNewFG        = "#79c0ff"
	colBtnDirectBG     = "#362814"
	colBtnDirectFG     = "#f0b754"
	colBtnSessNewBG    = "#182d22"
	colBtnSessNewFG    = "#7ee787"
	colFooterKeyFG     = "#79c0ff"
	colFooterDescFG    = "#7d8590"
	colModalBG         = "#1b1e25"
	colModalBorder     = "#5b9cf6"
	colModalDirectBdr  = "#d29922"
	colModalBtnBG      = "#242b38"
	colModalBtnFocusBG = "#264166"
	colModalDangerBG   = "#6b2229"
	colModalDangerFG   = "#ffdcd7"
	colModalDangerFoc  = "#a62632"
	colModalCreateBG   = "#1f4730"
	colModalCreateFG   = "#aff5b4"
	colModalCreateFoc  = "#2d6a45"
	colModalInputBG    = "#101318"
	colModalDirectFoc  = "#4e391b"
	colDirectListBG    = "#141820"
	colToastInfoBG     = "#1b2c3d"
	colToastInfoFG     = "#a5d6ff"
	colToastWarnBG     = "#3d2c12"
	colToastWarnFG     = "#f0b754"
	colToastErrBG      = "#4b1f24"
	colToastErrFG      = "#ffdcd7"
)

type clientStyle struct {
	icon   string
	idle   string
	strong string
}

var clientStyles = map[string]clientStyle{
	"claude-gw":     {icon: "●", idle: "#58a6ff", strong: "#58a6ff"},
	"claude-direct": {icon: "⚡", idle: "#d29922", strong: "#f0b754"},
	"codex":         {icon: "⚡", idle: "#a371f7", strong: "#bc8cff"},
	"agy":           {icon: "⚡", idle: "#39c5cf", strong: "#56d4dd"},
	"tool":          {icon: "◇", idle: "#79c0ff", strong: "#79c0ff"},
}

func pathBasename(path string) string {
	trimmed := strings.TrimRight(path, "/")
	if trimmed == "" {
		return ""
	}
	return filepath.Base(trimmed)
}

func renderEmptyRow(msg, key string) ListRow {
	return ListRow{
		Kind:       "EMPTY",
		Key:        key,
		Selectable: false,
		Main:       []TextSpan{{Text: "  " + msg, FG: "#6e7681", Italic: true}},
	}
}

func renderWindowRow(w WindowInfo) ListRow {
	winCopy := w
	mode := w.clientMode()
	tag := clientModeLabel(mode)
	cs, ok := clientStyles[mode]
	if !ok {
		cs = clientStyle{icon: "●", idle: "#3fb950", strong: "#3fb950"}
	}

	var mainSpans []TextSpan
	switch {
	case w.Bell:
		mainSpans = append(mainSpans,
			TextSpan{Text: "\U0001f514 ", FG: "#f85149", Bold: true},
			TextSpan{Text: "#" + w.Index + " ", FG: "#f0883e", Bold: true},
		)
	case mode == "claude-gw":
		mainSpans = append(mainSpans,
			TextSpan{Text: "● ", FG: "#3fb950", Bold: w.Active},
			TextSpan{Text: "#" + w.Index + " ", FG: "#58a6ff", Bold: true},
		)
	case mode == "claude-direct" || mode == "codex" || mode == "agy":
		mainSpans = append(mainSpans,
			TextSpan{Text: cs.icon + " ", FG: cs.strong, Bold: true},
			TextSpan{Text: "#" + w.Index + " ", FG: cs.strong, Bold: true},
		)
	case mode == "tool":
		mainSpans = append(mainSpans,
			TextSpan{Text: "◇ ", FG: "#79c0ff", Bold: true},
			TextSpan{Text: "#" + w.Index + " ", FG: "#58a6ff", Bold: true},
		)
	default:
		mainSpans = append(mainSpans,
			TextSpan{Text: "● ", FG: "#3fb950", Bold: w.Active},
			TextSpan{Text: "#" + w.Index + " ", FG: "#58a6ff", Bold: true},
		)
	}

	if tag != "" && mode != "tool" {
		strong := w.Active || mode != "claude-gw"
		fg := cs.idle
		if strong {
			fg = cs.strong
		}
		mainSpans = append(mainSpans, TextSpan{Text: "[" + tag + "] ", FG: fg, Bold: strong})
	}

	titleFG := "#e6edf3"
	titleBold := false
	if w.Active || w.Bell {
		titleFG = "#f0f6fc"
		titleBold = true
	}
	mainSpans = append(mainSpans, TextSpan{Text: w.Title, FG: titleFG, Bold: titleBold})

	var auxSpans []TextSpan
	if mode == "tool" {
		auxSpans = append(auxSpans, TextSpan{Text: ui("row.tool_window_aux"), FG: "#79c0ff"})
	} else {
		auxLabel := pathBasename(w.Proj)
		if auxLabel == "" {
			auxLabel = w.Name
		}
		auxSpans = append(auxSpans, TextSpan{Text: auxLabel, FG: "#8b949e"})
	}
	if w.Bell {
		auxSpans = append(auxSpans, TextSpan{Text: ui("row.bell_suffix"), FG: "#f0883e", Bold: true})
	} else if w.Active {
		auxSpans = append(auxSpans, TextSpan{Text: ui("row.active_suffix"), FG: "#3fb950"})
	}

	return ListRow{
		Kind:       "WIN",
		Key:        "win:" + w.Index,
		Selectable: true,
		Bell:       w.Bell,
		ActiveWin:  w.Active,
		Main:       mainSpans,
		Aux:        auxSpans,
		Win:        &winCopy,
	}
}

func renderToolRow(t ToolInfo) ListRow {
	toolCopy := t
	if t.IsWarning {
		return ListRow{
			Kind:       "WARN",
			Key:        "warn:" + t.Label,
			Selectable: false,
			Main: []TextSpan{
				{Text: "⚠ ", FG: "#d29922", Bold: true},
				{Text: t.Label, FG: "#e3b341"},
			},
			Tool: &toolCopy,
		}
	}
	if t.DirectAgent != "" {
		lblFG := "#f0e6d2"
		lblBold := false
		if t.OpenWin != "" {
			lblFG = "#ffd88a"
			lblBold = true
		}
		var aux []TextSpan
		if t.OpenWin != "" {
			aux = []TextSpan{{Text: "● #" + t.OpenWin, FG: "#3fb950", Bold: true}}
		} else {
			aux = []TextSpan{{Text: ui("row.direct_tool_aux"), FG: "#c99a49"}}
		}
		return ListRow{
			Kind:       "TOOL",
			Key:        "tool:" + t.Name,
			Selectable: true,
			Main: []TextSpan{
				{Text: "⚡ ", FG: "#f0b754", Bold: true},
				{Text: t.Label, FG: lblFG, Bold: lblBold},
			},
			Aux:  aux,
			Tool: &toolCopy,
		}
	}
	lblFG := "#e6edf3"
	lblBold := false
	if t.OpenWin != "" {
		lblFG = "#f0f6fc"
		lblBold = true
	}
	var aux []TextSpan
	if t.OpenWin != "" {
		aux = []TextSpan{{Text: "● #" + t.OpenWin, FG: "#3fb950", Bold: true}}
	}
	return ListRow{
		Kind:       "TOOL",
		Key:        "tool:" + t.Name,
		Selectable: true,
		Main: []TextSpan{
			{Text: "◇ ", FG: "#79c0ff", Bold: true},
			{Text: t.Label, FG: lblFG, Bold: lblBold},
		},
		Aux:  aux,
		Tool: &toolCopy,
	}
}

func renderProjectRow(p ProjectInfo, dupNames map[string]bool) ListRow {
	projCopy := p
	base := pathBasename(p.CWD)
	if base == "" {
		base = p.CWD
	}
	parts := []TextSpan{
		{Text: "★ ", FG: "#e3b341"},
		{Text: base, FG: "#e6edf3", Bold: true},
	}
	if dupNames[base] {
		parent := pathBasename(filepath.Dir(strings.TrimRight(p.CWD, "/")))
		if parent != "" {
			parts = append(parts, TextSpan{Text: " (" + parent + ")", FG: "#6e7681"})
		}
	}

	openByMode := make(map[string][]string)
	var openModeOrder []string
	var unmodeOpen []string
	for _, tag := range p.OpenWindows {
		if tag.Mode != "" {
			if _, exists := openByMode[tag.Mode]; !exists {
				openModeOrder = append(openModeOrder, tag.Mode)
			}
			openByMode[tag.Mode] = append(openByMode[tag.Mode], "#"+tag.Index)
		} else if tag.Index != "" {
			unmodeOpen = append(unmodeOpen, "#"+tag.Index)
		}
	}

	if len(p.Clients) > 0 {
		parts = append(parts, TextSpan{Text: " "})
		for _, mode := range p.Clients {
			label := clientModeLabel(mode)
			if label == "" {
				continue
			}
			cs, ok := clientStyles[mode]
			if !ok {
				cs = clientStyle{icon: "●", idle: "#8b949e", strong: "#e6edf3"}
			}
			wins, hasWins := openByMode[mode]
			delete(openByMode, mode)
			if hasWins && len(wins) > 0 {
				runIcon := cs.icon
				fg := cs.strong
				if mode == "claude-gw" {
					runIcon = "●"
					fg = "#3fb950"
				}
				parts = append(parts, TextSpan{
					Text: " [" + runIcon + label + " " + strings.Join(wins, ",") + "]",
					FG:   fg,
					Bold: true,
				})
			} else {
				parts = append(parts, TextSpan{Text: " [" + label + "]", FG: cs.idle})
			}
		}
	}

	for _, mode := range openModeOrder {
		wins, ok := openByMode[mode]
		if !ok || len(wins) == 0 {
			continue
		}
		label := clientModeLabel(mode)
		if label == "" {
			label = mode
		}
		cs, ok := clientStyles[mode]
		if !ok {
			cs = clientStyle{icon: "●", idle: "#8b949e", strong: "#3fb950"}
		}
		runIcon := cs.icon
		if mode == "claude-gw" {
			runIcon = "●"
		}
		parts = append(parts, TextSpan{
			Text: " [" + runIcon + label + " " + strings.Join(wins, ",") + "]",
			FG:   cs.strong,
			Bold: true,
		})
	}

	if len(unmodeOpen) > 0 {
		parts = append(parts, TextSpan{Text: "  ● " + strings.Join(unmodeOpen, ","), FG: "#3fb950", Bold: true})
	} else if len(p.OpenWindows) == 0 && p.OpenWin != "" {
		parts = append(parts, TextSpan{Text: "  ● #" + p.OpenWin, FG: "#3fb950", Bold: true})
	}

	var aux []TextSpan
	if p.Meta != "" {
		aux = []TextSpan{{Text: p.Meta, FG: "#7d8590"}}
	}
	return ListRow{
		Kind:       "PROJECT",
		Key:        "proj:" + p.CWD,
		Selectable: true,
		Main:       parts,
		Aux:        aux,
		Project:    &projCopy,
	}
}

func renderDirRow(e DirEntryInfo) ListRow {
	dirCopy := e
	if e.IsParent {
		return ListRow{
			Kind:       "DIR",
			Key:        "dir:..",
			Selectable: true,
			Main: []TextSpan{
				{Text: "↰ ", FG: "#8b949e"},
				{Text: ui("row.parent_dir"), FG: "#c9d1d9", Bold: true},
			},
			Dir: &dirCopy,
		}
	}
	var parts []TextSpan
	if e.Depth > 0 {
		parts = append(parts, TextSpan{Text: strings.Repeat("  ", e.Depth)})
	}
	if e.HasChildren {
		if e.Expanded {
			parts = append(parts, TextSpan{Text: "▾ ", FG: "#79c0ff", Bold: true})
		} else {
			parts = append(parts, TextSpan{Text: "▸ ", FG: "#8b949e"})
		}
	} else if e.Depth > 0 {
		parts = append(parts, TextSpan{Text: "  "})
	}
	parts = append(parts, TextSpan{Text: "\U0001f4c1 ", FG: "#79c0ff"})
	nameFG := "#e6edf3"
	if e.Expanded {
		nameFG = "#f0f6fc"
	}
	parts = append(parts, TextSpan{Text: e.Name + "/", FG: nameFG, Bold: e.Expanded})
	return ListRow{
		Kind:       "DIR",
		Key:        "dir:" + e.Path,
		Selectable: true,
		Main:       parts,
		Dir:        &dirCopy,
	}
}

func renderSessionRow(s SessionInfo) ListRow {
	sessCopy := s
	mode := s.Mode
	if mode == "" {
		if s.Provider == "agy" || s.Provider == "codex" {
			mode = s.Provider
		} else {
			mode = "claude-gw"
		}
	}
	tag := clientModeLabel(mode)
	cs, ok := clientStyles[mode]
	if !ok {
		cs = clientStyle{icon: "●", idle: "#58a6ff", strong: "#58a6ff"}
	}

	var mainSpans []TextSpan
	var auxSpans []TextSpan
	var key string

	switch {
	case s.IsOpen:
		isDirect := mode == "claude-direct" || mode == "codex" || mode == "agy"
		if isDirect {
			mainSpans = append(mainSpans,
				TextSpan{Text: "⚡ ", FG: cs.strong, Bold: true},
				TextSpan{Text: "#" + s.WinIndex + " ", FG: cs.strong, Bold: true},
			)
		} else {
			mainSpans = append(mainSpans,
				TextSpan{Text: "● ", FG: "#3fb950", Bold: true},
				TextSpan{Text: "#" + s.WinIndex + " ", FG: "#3fb950", Bold: true},
			)
		}
		if tag != "" {
			mainSpans = append(mainSpans, TextSpan{Text: "[" + tag + "] ", FG: cs.strong, Bold: true})
		}
		mainSpans = append(mainSpans, TextSpan{Text: s.Title, FG: "#f0f6fc", Bold: true})
		auxSpans = append(auxSpans, TextSpan{Text: ui("row.session_open"), FG: "#3fb950", Bold: true})
		if s.Meta != "" {
			auxSpans = append(auxSpans, TextSpan{Text: ui("row.session_meta_suffix", "meta", s.Meta), FG: "#8b949e"})
		}
		key = "sess:win:" + s.WinIndex
	case mode == "agy" || mode == "codex" || mode == "claude-direct":
		mainSpans = []TextSpan{
			{Text: cs.icon + " ", FG: cs.strong, Bold: true},
			{Text: "[" + tag + "] ", FG: cs.strong, Bold: true},
			{Text: s.Title, FG: "#f0e6d2"},
		}
		meta := s.Meta
		if meta == "" {
			meta = ui("row.direct_tool_aux")
		}
		auxSpans = []TextSpan{{Text: meta, FG: cs.idle}}
		if s.Provider == "agy" || s.Provider == "codex" {
			key = "sess:" + s.Provider + ":" + s.SID
		} else {
			key = "sess:id:" + s.SID
		}
	default:
		mainSpans = append(mainSpans, TextSpan{Text: "○ ", FG: "#6e7681"})
		if tag != "" {
			mainSpans = append(mainSpans, TextSpan{Text: "[" + tag + "] ", FG: cs.idle})
		}
		mainSpans = append(mainSpans, TextSpan{Text: s.Title, FG: "#e6edf3"})
		meta := s.Meta
		if meta == "" {
			meta = ui("row.session_history")
		}
		auxSpans = []TextSpan{{Text: meta, FG: "#8b949e"}}
		key = "sess:id:" + s.SID
	}

	return ListRow{
		Kind:       "SESSION",
		Key:        key,
		Selectable: true,
		Main:       mainSpans,
		Aux:        auxSpans,
		Session:    &sessCopy,
	}
}

func renderDirectSessionRow(item DirectSessionInfo) ListRow {
	itemCopy := item
	mode := item.Agent
	cs, ok := clientStyles[mode]
	if !ok {
		mode = "agy"
		cs = clientStyle{icon: "⚡", idle: "#d29922", strong: "#f0b754"}
	}
	tag := clientModeLabel(mode)
	if tag == "" {
		if item.Agent == "agy" {
			tag = "AGY"
		} else {
			tag = "Codex"
		}
	}
	titleFG := "#e6edf3"
	if item.IsCWDMatch {
		titleFG = "#f0f6fc"
	}
	mainSpans := []TextSpan{
		{Text: "⚡ ", FG: cs.strong, Bold: true},
		{Text: "[" + tag + "] ", FG: cs.strong, Bold: true},
		{Text: item.Title, FG: titleFG, Bold: item.IsCWDMatch},
	}
	auxSpans := []TextSpan{{Text: item.Meta, FG: "#8b949e"}}
	if item.IsCWDMatch {
		auxSpans = append(auxSpans, TextSpan{Text: " · " + ui("direct.cwd_badge"), FG: "#3fb950", Bold: true})
	}
	return ListRow{
		Kind:       "DIRECT_SESS",
		Key:        "direct:" + item.Agent + ":" + item.SID,
		Selectable: true,
		Main:       mainSpans,
		Aux:        auxSpans,
		DirectSess: &itemCopy,
	}
}

func buildRunningRows(windows []WindowInfo, query string) []ListRow {
	var out []ListRow
	for _, w := range windows {
		if matchesQuery(query, w.Title, w.Name, w.Proj, w.Index, w.SID, modeSearchTerms(w.clientMode())) {
			out = append(out, renderWindowRow(w))
		}
	}
	if len(out) > 0 {
		return out
	}
	if len(windows) > 0 && strings.TrimSpace(query) != "" {
		return []ListRow{renderEmptyRow(ui("empty.running_filter"), "empty:running:filter")}
	}
	return []ListRow{renderEmptyRow(ui("empty.running"), "empty:running")}
}

func buildToolRows(tools []ToolInfo, query string) []ListRow {
	unfiltered := strings.TrimSpace(query) == ""
	var out []ListRow
	for _, t := range tools {
		if (t.IsWarning && unfiltered) || matchesQuery(query, t.Label, t.Name) {
			out = append(out, renderToolRow(t))
		}
	}
	if len(out) > 0 {
		return out
	}
	if len(tools) > 0 && !unfiltered {
		return []ListRow{renderEmptyRow(ui("empty.tools_filter"), "empty:tools:filter")}
	}
	return []ListRow{renderEmptyRow(ui("empty.tools"), "empty:tools")}
}

func buildRecentRows(projects []ProjectInfo, query string) []ListRow {
	counts := make(map[string]int, len(projects))
	for _, p := range projects {
		base := pathBasename(p.CWD)
		if base == "" {
			base = p.CWD
		}
		counts[base]++
	}
	dupNames := make(map[string]bool)
	for k, v := range counts {
		if v > 1 {
			dupNames[k] = true
		}
	}

	var out []ListRow
	for _, p := range projects {
		var openParts []string
		for _, w := range p.OpenWindows {
			openParts = append(openParts, "#"+w.Index+" "+modeSearchTerms(w.Mode))
		}
		var clientParts []string
		for _, m := range p.Clients {
			clientParts = append(clientParts, modeSearchTerms(m))
		}
		openWinTag := ""
		if p.OpenWin != "" {
			openWinTag = "#" + p.OpenWin
		}
		if matchesQuery(query, pathBasename(p.CWD), p.CWD, p.Meta, openWinTag, strings.Join(openParts, " "), strings.Join(clientParts, " ")) {
			out = append(out, renderProjectRow(p, dupNames))
		}
	}
	if len(out) > 0 {
		return out
	}
	if len(projects) > 0 && strings.TrimSpace(query) != "" {
		return []ListRow{renderEmptyRow(ui("empty.recent_filter"), "empty:recent:filter")}
	}
	return []ListRow{renderEmptyRow(ui("empty.recent"), "empty:recent")}
}

func buildDirRows(entries []DirEntryInfo, errStr, query string) []ListRow {
	filtering := strings.TrimSpace(query) != ""
	var out []ListRow
	for _, e := range entries {
		if !filtering || (!e.IsParent && matchesQuery(query, e.Name, e.Path)) {
			out = append(out, renderDirRow(e))
		}
	}
	if len(out) > 0 {
		return out
	}
	if errStr != "" {
		return []ListRow{renderEmptyRow(ui("empty.dirs_error", "error", errStr), "empty:dirs:err")}
	}
	if filtering {
		return []ListRow{renderEmptyRow(ui("empty.dirs_filter"), "empty:dirs:filter")}
	}
	return []ListRow{renderEmptyRow(ui("empty.dirs"), "empty:dirs")}
}

func buildSessionRows(sessions []SessionInfo, query string) []ListRow {
	var out []ListRow
	for _, s := range sessions {
		mode := s.Mode
		if mode == "" {
			mode = s.Provider
		}
		if matchesQuery(query, s.Title, s.Meta, s.SID, s.WinIndex, modeSearchTerms(mode)) {
			out = append(out, renderSessionRow(s))
		}
	}
	if len(out) > 0 {
		return out
	}
	if len(sessions) > 0 && strings.TrimSpace(query) != "" {
		return []ListRow{renderEmptyRow(ui("empty.sessions_filter"), "empty:sess:filter")}
	}
	return []ListRow{renderEmptyRow(ui("empty.sessions"), "empty:sess")}
}

func buildDirectSessionRows(sessions []DirectSessionInfo) []ListRow {
	out := make([]ListRow, 0, len(sessions))
	for _, s := range sessions {
		out = append(out, renderDirectSessionRow(s))
	}
	return out
}

// ── Cell-grid Canvas & Truecolor ANSI Serializer ─────────────────────────────

type cellStyle struct {
	fg     string
	bg     string
	bold   bool
	italic bool
	dim    bool
}

type gridCell struct {
	ch    string // empty string when continuation of a wide character
	cont  bool
	style cellStyle
}

type canvas struct {
	w     int
	h     int
	cells []gridCell
}

func newCanvas(w, h int, bg string) *canvas {
	if w < 1 {
		w = 1
	}
	if h < 1 {
		h = 1
	}
	c := &canvas{
		w:     w,
		h:     h,
		cells: make([]gridCell, w*h),
	}
	base := gridCell{ch: " ", style: cellStyle{fg: colTextFG, bg: bg}}
	for i := range c.cells {
		c.cells[i] = base
	}
	return c
}

func (c *canvas) clearCell(x, y int, bg string) {
	if x < 0 || x >= c.w || y < 0 || y >= c.h {
		return
	}
	idx := y*c.w + x
	if c.cells[idx].cont && x > 0 {
		c.cells[idx-1].ch = " "
		c.cells[idx-1].cont = false
	}
	if !c.cells[idx].cont && x+1 < c.w && c.cells[idx+1].cont {
		c.cells[idx+1].ch = " "
		c.cells[idx+1].cont = false
	}
	c.cells[idx] = gridCell{ch: " ", style: cellStyle{fg: colTextFG, bg: bg}}
}

func (c *canvas) fillRect(x0, y0, x1, y1 int, bg string) {
	if x0 < 0 {
		x0 = 0
	}
	if y0 < 0 {
		y0 = 0
	}
	if x1 > c.w {
		x1 = c.w
	}
	if y1 > c.h {
		y1 = c.h
	}
	for y := y0; y < y1; y++ {
		for x := x0; x < x1; x++ {
			c.clearCell(x, y, bg)
		}
	}
}

func (c *canvas) dimAll() {
	for i := range c.cells {
		c.cells[i].style.dim = true
	}
}

func (c *canvas) setSingle(x, y int, ch string, st cellStyle) {
	if x < 0 || x >= c.w || y < 0 || y >= c.h {
		return
	}
	idx := y*c.w + x
	if c.cells[idx].cont && x > 0 {
		c.cells[idx-1].ch = " "
		c.cells[idx-1].cont = false
	}
	if x+1 < c.w && c.cells[idx+1].cont {
		c.cells[idx+1].ch = " "
		c.cells[idx+1].cont = false
	}
	if st.bg == "" {
		st.bg = c.cells[idx].style.bg
	}
	if st.fg == "" {
		st.fg = colTextFG
	}
	c.cells[idx] = gridCell{ch: ch, cont: false, style: st}
}

// drawText writes s within [x, maxX) and returns the next x column.
func (c *canvas) drawText(x, y, maxX int, s string, st cellStyle) int {
	if y < 0 || y >= c.h || maxX <= x || x >= c.w {
		return x
	}
	if maxX > c.w {
		maxX = c.w
	}
	// If starting off-screen to the left, clip the left portion.
	if x < 0 {
		_, rest := takeColumns(s, -x)
		s = rest
		x = 0
	}
	avail := maxX - x
	if avail <= 0 || s == "" {
		return x
	}
	fit, _ := takeColumns(s, avail)
	curX := x
	for _, r := range fit {
		if r == '\n' || r == '\r' || r == '\t' {
			r = ' '
		}
		if r < 0x20 || r == 0x7f {
			continue
		}
		rs := string(r)
		rw := displayWidth(rs)
		if rw == 0 {
			// Combining mark or variation selector: attach to previous non-continuation cell if inside bounds.
			if curX > x {
				prev := curX - 1
				if c.cells[y*c.w+prev].cont && prev > 0 {
					prev--
				}
				c.cells[y*c.w+prev].ch += rs
			}
			continue
		}
		if curX+rw > maxX {
			break
		}
		idx := y*c.w + curX
		// Clean any broken wide-char neighbor.
		if c.cells[idx].cont && curX > 0 {
			c.cells[idx-1].ch = " "
			c.cells[idx-1].cont = false
		}
		cellSt := st
		if cellSt.bg == "" {
			cellSt.bg = c.cells[idx].style.bg
		}
		if cellSt.fg == "" {
			cellSt.fg = colTextFG
		}
		if rw == 2 {
			if curX+2 < c.w && c.cells[idx+2].cont {
				c.cells[idx+2].ch = " "
				c.cells[idx+2].cont = false
			}
			c.cells[idx] = gridCell{ch: rs, cont: false, style: cellSt}
			c.cells[idx+1] = gridCell{ch: "", cont: true, style: cellSt}
			curX += 2
		} else {
			if curX+1 < c.w && c.cells[idx+1].cont {
				c.cells[idx+1].ch = " "
				c.cells[idx+1].cont = false
			}
			c.cells[idx] = gridCell{ch: rs, cont: false, style: cellSt}
			curX++
		}
	}
	return curX
}

func (c *canvas) drawSpans(x, y, maxX int, spans []TextSpan, defaultBG string, ellipsis bool) int {
	if maxX <= x || y < 0 || y >= c.h {
		return x
	}
	avail := maxX - x
	totalW := spansWidth(spans)
	if !ellipsis || totalW <= avail {
		curX := x
		for _, sp := range spans {
			if curX >= maxX {
				break
			}
			bg := sp.BG
			if bg == "" {
				bg = defaultBG
			}
			curX = c.drawText(curX, y, maxX, sp.Text, cellStyle{
				fg:     sp.FG,
				bg:     bg,
				bold:   sp.Bold,
				italic: sp.Italic,
				dim:    sp.Dim,
			})
		}
		return curX
	}

	// Truncate with ellipsis.
	if avail == 1 {
		return c.drawText(x, y, maxX, "…", cellStyle{fg: "#6e7681", bg: defaultBG})
	}
	limit := x + avail - 1
	curX := x
	lastFG := "#8b949e"
	for _, sp := range spans {
		if curX >= limit {
			break
		}
		bg := sp.BG
		if bg == "" {
			bg = defaultBG
		}
		if sp.FG != "" {
			lastFG = sp.FG
		}
		curX = c.drawText(curX, y, limit, sp.Text, cellStyle{
			fg:     sp.FG,
			bg:     bg,
			bold:   sp.Bold,
			italic: sp.Italic,
			dim:    sp.Dim,
		})
	}
	return c.drawText(curX, y, maxX, "…", cellStyle{fg: lastFG, bg: defaultBG})
}

func (c *canvas) drawBox(x0, y0, x1, y1 int, borderFG, bg string) {
	if x1-x0 < 2 || y1-y0 < 2 {
		return
	}
	st := cellStyle{fg: borderFG, bg: bg}
	c.setSingle(x0, y0, "╭", st)
	c.setSingle(x1-1, y0, "╮", st)
	c.setSingle(x0, y1-1, "╰", st)
	c.setSingle(x1-1, y1-1, "╯", st)
	for x := x0 + 1; x < x1-1; x++ {
		c.setSingle(x, y0, "─", st)
		c.setSingle(x, y1-1, "─", st)
	}
	for y := y0 + 1; y < y1-1; y++ {
		c.setSingle(x0, y, "│", st)
		c.setSingle(x1-1, y, "│", st)
	}
}

func (c *canvas) drawHLine(x0, x1, y int, fg, bg string) {
	st := cellStyle{fg: fg, bg: bg}
	for x := x0; x < x1; x++ {
		c.setSingle(x, y, "─", st)
	}
}

func (c *canvas) drawVLine(x, y0, y1 int, fg, bg string) {
	st := cellStyle{fg: fg, bg: bg}
	for y := y0; y < y1; y++ {
		c.setSingle(x, y, "│", st)
	}
}

func (c *canvas) toLines() []string {
	lines := make([]string, c.h)
	for y := 0; y < c.h; y++ {
		var b strings.Builder
		b.Grow(c.w * 4)
		var cur cellStyle
		hasStyle := false
		rowOff := y * c.w
		for x := 0; x < c.w; x++ {
			cell := c.cells[rowOff+x]
			if cell.cont {
				continue
			}
			if !hasStyle || cell.style != cur {
				writeSGR(&b, cell.style)
				cur = cell.style
				hasStyle = true
			}
			if cell.ch == "" {
				b.WriteByte(' ')
			} else {
				b.WriteString(cell.ch)
			}
		}
		b.WriteString("\x1b[0m")
		lines[y] = b.String()
	}
	return lines
}

func writeSGR(b *strings.Builder, st cellStyle) {
	b.WriteString("\x1b[0")
	if st.bold {
		b.WriteString(";1")
	}
	if st.dim {
		b.WriteString(";2")
	}
	if st.italic {
		b.WriteString(";3")
	}
	if r, g, bl, ok := parseHexColor(st.fg); ok {
		b.WriteString(";38;2;")
		b.WriteString(strconv.Itoa(r))
		b.WriteByte(';')
		b.WriteString(strconv.Itoa(g))
		b.WriteByte(';')
		b.WriteString(strconv.Itoa(bl))
	}
	if r, g, bl, ok := parseHexColor(st.bg); ok {
		b.WriteString(";48;2;")
		b.WriteString(strconv.Itoa(r))
		b.WriteByte(';')
		b.WriteString(strconv.Itoa(g))
		b.WriteByte(';')
		b.WriteString(strconv.Itoa(bl))
	}
	b.WriteByte('m')
}

func parseHexColor(hex string) (int, int, int, bool) {
	if len(hex) != 7 || hex[0] != '#' {
		return 0, 0, 0, false
	}
	r, err1 := strconv.ParseInt(hex[1:3], 16, 32)
	g, err2 := strconv.ParseInt(hex[3:5], 16, 32)
	b, err3 := strconv.ParseInt(hex[5:7], 16, 32)
	if err1 != nil || err2 != nil || err3 != nil {
		return 0, 0, 0, false
	}
	return int(r), int(g), int(b), true
}

func spansWidth(spans []TextSpan) int {
	total := 0
	for _, sp := range spans {
		total += displayWidth(sp.Text)
	}
	return total
}

func truncateText(s string, maxCols int) string {
	if maxCols <= 0 {
		return ""
	}
	if displayWidth(s) <= maxCols {
		return s
	}
	if maxCols == 1 {
		return "…"
	}
	head, _ := takeColumns(s, maxCols-1)
	return head + "…"
}

// ── Full-screen Composer ─────────────────────────────────────────────────────

type frameBuilder struct {
	st         *AppState
	c          *canvas
	hits       []HitRect
	listRects  map[string][4]int
	listHeight map[string]int
	cursorX    int
	cursorY    int
	showCursor bool
	narrow     bool
}

func (fb *frameBuilder) addHit(h HitRect) {
	if h.X1 <= h.X0 || h.Y1 <= h.Y0 {
		return
	}
	fb.hits = append(fb.hits, h)
}

func (fb *frameBuilder) listState(name string) *ListViewState {
	if fb.st.Lists != nil {
		if lv, ok := fb.st.Lists[name]; ok && lv != nil {
			return lv
		}
	}
	return &ListViewState{Index: -1}
}

func (fb *frameBuilder) drawButton(x, y, maxX int, id, label, fg, bg string, bold bool, kind HitKind) int {
	if x >= maxX {
		return x
	}
	padded := " " + label + " "
	w := displayWidth(padded)
	if x+w > maxX {
		avail := maxX - x
		if avail <= 0 {
			return x
		}
		if avail >= 3 {
			padded = " " + truncateText(label, avail-2) + " "
		} else {
			padded = truncateText(label, avail)
		}
		w = displayWidth(padded)
	}
	fb.c.fillRect(x, y, x+w, y+1, bg)
	fb.c.drawText(x, y, x+w, padded, cellStyle{fg: fg, bg: bg, bold: bold})
	fb.addHit(HitRect{X0: x, Y0: y, X1: x + w, Y1: y + 1, Kind: kind, ID: id})
	return x + w
}

func (fb *frameBuilder) drawPill(x, y, maxX int, label, fg, bg string, bold bool) int {
	if x >= maxX {
		return x
	}
	padded := " " + label + " "
	w := displayWidth(padded)
	if x+w > maxX {
		avail := maxX - x
		if avail < 3 {
			return x
		}
		padded = " " + truncateText(label, avail-2) + " "
		w = displayWidth(padded)
	}
	fb.c.fillRect(x, y, x+w, y+1, bg)
	fb.c.drawText(x, y, x+w, padded, cellStyle{fg: fg, bg: bg, bold: bold})
	return x + w
}

func (fb *frameBuilder) drawInputBox(x0, y, x1 int, value, placeholder string, cursorRune int, focused bool, bg, focusBG string, hitKind HitKind, hitID string) {
	if x1 <= x0 {
		return
	}
	boxBG := bg
	if focused {
		boxBG = focusBG
	}
	fb.c.fillRect(x0, y, x1, y+1, boxBG)
	fb.addHit(HitRect{X0: x0, Y0: y, X1: x1, Y1: y + 1, Kind: hitKind, ID: hitID})

	innerX0 := x0 + 1
	innerX1 := x1 - 1
	if innerX1 <= innerX0 {
		innerX0 = x0
		innerX1 = x1
	}
	avail := innerX1 - innerX0
	if avail <= 0 {
		return
	}

	if value == "" {
		fb.c.drawText(innerX0, y, innerX1, truncateText(placeholder, avail), cellStyle{fg: colFilterHintFG, bg: boxBG})
		if focused {
			fb.cursorX = innerX0
			fb.cursorY = y
			fb.showCursor = true
		}
		return
	}

	runes := []rune(value)
	if cursorRune < 0 {
		cursorRune = 0
	}
	if cursorRune > len(runes) {
		cursorRune = len(runes)
	}
	beforeCursor := string(runes[:cursorRune])
	beforeW := displayWidth(beforeCursor)

	// Horizontal scroll so cursor stays visible inside [innerX0, innerX1).
	scrollCols := 0
	if beforeW >= avail {
		scrollCols = beforeW - avail + 1
	}
	visible := value
	if scrollCols > 0 {
		_, visible = takeColumns(value, scrollCols)
	}
	textFG := colTextFG
	if focused {
		textFG = "#ffffff"
	}
	fb.c.drawText(innerX0, y, innerX1, visible, cellStyle{fg: textFG, bg: boxBG})
	if focused {
		cx := innerX0 + beforeW - scrollCols
		if cx >= innerX1 {
			cx = innerX1 - 1
		}
		if cx < innerX0 {
			cx = innerX0
		}
		fb.cursorX = cx
		fb.cursorY = y
		fb.showCursor = true
	}
}

func renderFrame(st *AppState, width, height int) RenderOutput {
	if width < 1 {
		width = 1
	}
	if height < 1 {
		height = 1
	}
	if st == nil {
		st = &AppState{}
	}

	narrow := width < narrowBreakpoint
	baseBG := ""
	if narrow {
		baseBG = colNarrowBG
	}

	fb := &frameBuilder{
		st:         st,
		c:          newCanvas(width, height, baseBG),
		listRects:  make(map[string][4]int),
		listHeight: make(map[string]int),
		narrow:     narrow,
	}

	if narrow {
		fb.renderNarrow(width, height)
	} else {
		fb.renderWide(width, height)
	}

	if st.Toast != nil && st.Toast.Text != "" {
		fb.renderToast(width, height)
	}

	if st.Modal != ModalNone {
		// Clear background hits so clicks cannot leak through an open modal.
		fb.hits = nil
		fb.showCursor = false
		fb.c.dimAll()
		switch st.Modal {
		case ModalConfirm:
			fb.renderConfirmModal(width, height)
		case ModalMkdir:
			fb.renderMkdirModal(width, height)
		case ModalDirect:
			fb.renderDirectModal(width, height)
		}
	}

	return RenderOutput{
		Lines:      fb.c.toLines(),
		Hits:       fb.hits,
		ListRects:  fb.listRects,
		ListHeight: fb.listHeight,
		CursorX:    fb.cursorX,
		CursorY:    fb.cursorY,
		ShowCursor: fb.showCursor,
	}
}

func (fb *frameBuilder) countBells() int {
	n := 0
	for _, w := range fb.st.Windows {
		if w.Bell {
			n++
		}
	}
	return n
}

func (fb *frameBuilder) renderWide(width, height int) {
	// Outer card: edge-to-edge in "once" mode; 1-row/2-col centered margin (max 200 cols) in "loop" mode.
	x0, y0, x1, y1 := 0, 0, width, height
	if fb.st.Mode != "once" && width >= 44 && height >= 10 {
		cardW := width - 4
		if cardW > 200 {
			cardW = 200
		}
		x0 = (width - cardW) / 2
		x1 = x0 + cardW
		y0 = 1
		y1 = height - 1
	}

	fb.c.fillRect(x0, y0, x1, y1, colFrameBG)
	fb.c.drawBox(x0, y0, x1, y1, colFrameBorder, colFrameBG)

	ix0, iy0 := x0+1, y0+1
	ix1, iy1 := x1-1, y1-1
	innerW := ix1 - ix0
	innerH := iy1 - iy0
	if innerW < 4 || innerH < 4 {
		return
	}

	// Header: row iy0 (content) + row iy0+1 (divider).
	fb.renderWideHeader(ix0, iy0, ix1)
	fb.c.drawHLine(ix0, ix1, iy0+1, colDivider, colFrameBG)

	// Footer: bottom 2 rows (divider + footer bar) if enough vertical room.
	bodyY0 := iy0 + 2
	bodyY1 := iy1
	if innerH >= 6 {
		footerY := iy1 - 1
		fb.c.drawHLine(ix0, ix1, footerY-1, colDivider, colFrameBG)
		fb.renderFooter(ix0, footerY, ix1, colHeaderBG)
		bodyY1 = footerY - 1
	}
	bodyH := bodyY1 - bodyY0
	if bodyH < 2 {
		return
	}

	// Columns: left = max(38, innerW*45/100), divider 1 col, right = remainder.
	leftW := innerW * 45 / 100
	if leftW < 38 {
		leftW = 38
	}
	if leftW > innerW-20 {
		leftW = innerW / 2
	}
	divX := ix0 + leftW
	rightX0 := divX + 1
	fb.c.drawVLine(divX, bodyY0, bodyY1, colDivider, colFrameBG)

	// Left column: running pane (top) + tools pane (bottom).
	toolsRows := len(fb.listState("tools").Rows)
	if toolsRows == 0 {
		toolsRows = len(fb.st.Tools)
	}
	if toolsRows == 0 {
		toolsRows = 1
	}
	toolsH := toolsRows + 2 // 1 divider + 1 header + rows
	if toolsH < 4 {
		toolsH = 4
	}
	if toolsH > 14 {
		toolsH = 14
	}
	if toolsH > bodyH-3 {
		toolsH = bodyH / 2
	}
	if toolsH < 2 {
		toolsH = 2
	}
	toolsY0 := bodyY1 - toolsH
	if toolsY0 < bodyY0+2 {
		toolsY0 = bodyY0 + 2
	}

	fb.renderRunningPane(ix0, bodyY0, divX, toolsY0, false)
	if toolsY0 < bodyY1 {
		fb.c.drawHLine(ix0, divX, toolsY0, colDivider, colFrameBG)
		fb.renderToolsPane(ix0, toolsY0+1, divX, bodyY1, false)
	}

	// Right column: sessions subview OR recent (top ~46%) + dirs (bottom).
	if fb.st.SessionsOpen {
		fb.renderSessionsPane(rightX0, bodyY0, ix1, bodyY1, false)
	} else {
		recentH := bodyH * 46 / 100
		if recentH < 3 {
			recentH = 3
		}
		if recentH > bodyH-4 {
			recentH = bodyH / 2
		}
		dirsY0 := bodyY0 + recentH
		fb.renderRecentPane(rightX0, bodyY0, ix1, dirsY0, false)
		if dirsY0 < bodyY1 {
			fb.c.drawHLine(rightX0, ix1, dirsY0, colDivider, colFrameBG)
			fb.renderDirsPane(rightX0, dirsY0+1, ix1, bodyY1, false)
		}
	}
}

func (fb *frameBuilder) renderWideHeader(x0, y, x1 int) {
	fb.c.fillRect(x0, y, x1, y+1, colHeaderBG)
	w := x1 - x0

	filterW := 36
	if w < 110 {
		filterW = 24
	}
	if filterW > w/2 {
		filterW = w / 3
	}
	if filterW < 14 {
		filterW = 14
	}
	filterX1 := x1 - 1
	filterX0 := filterX1 - filterW
	if filterX0 < x0+12 {
		filterX0 = x0 + 12
	}

	curX := x0 + 1
	brand := ui("header.brand")
	curX = fb.c.drawText(curX, y, filterX0-1, brand, cellStyle{fg: colBrandFG, bg: colHeaderBG, bold: true})
	curX += 2

	winCount := len(fb.st.Windows)
	runLabel := ui("header.running_pill", "count", strconv.Itoa(winCount))
	if winCount > 0 {
		curX = fb.drawPill(curX, y, filterX0-1, runLabel, colRunPillFG, colRunPillBG, true)
	} else {
		curX = fb.drawPill(curX, y, filterX0-1, runLabel, colRunPillIdleFG, colRunPillIdleBG, false)
	}
	curX++

	bellCount := fb.countBells()
	if bellCount > 0 {
		bellLabel := ui("header.bell_pill", "count", strconv.Itoa(bellCount))
		curX = fb.drawPill(curX, y, filterX0-1, bellLabel, colBellPillFG, colBellPillBG, true)
		curX++
	}

	_ = fb.drawButton(curX, y, filterX0-1, "btn-shell", ui("header.shell_button"), colShellBtnFG, colShellBtnBG, true, HitButton)

	filterFocused := fb.st.FocusedArea == "filter" && fb.st.Modal == ModalNone
	fb.drawInputBox(filterX0, y, filterX1, fb.st.FilterQuery, ui("header.filter_placeholder"), fb.st.FilterCursor, filterFocused, colFilterBG, colFilterFocusBG, HitFilter, "filter")
}

func (fb *frameBuilder) renderNarrow(width, height int) {
	fb.c.fillRect(0, 0, width, height, colNarrowBG)
	if height < 3 {
		return
	}

	// Row 0: brand + pills + shell button.
	fb.c.fillRect(0, 0, width, 1, colNarrowHeaderBG)
	curX := 1
	curX = fb.c.drawText(curX, 0, width-1, ui("header.brand"), cellStyle{fg: colBrandFG, bg: colNarrowHeaderBG, bold: true})
	curX++
	winCount := len(fb.st.Windows)
	runLabel := ui("header.running_pill", "count", strconv.Itoa(winCount))
	if winCount > 0 {
		curX = fb.drawPill(curX, 0, width-1, runLabel, colRunPillFG, colRunPillBG, true)
	} else {
		curX = fb.drawPill(curX, 0, width-1, runLabel, colRunPillIdleFG, colRunPillIdleBG, false)
	}
	curX++
	bellCount := fb.countBells()
	if bellCount > 0 && curX+8 < width {
		bellLabel := ui("header.bell_pill", "count", strconv.Itoa(bellCount))
		curX = fb.drawPill(curX, 0, width-1, bellLabel, colBellPillFG, colBellPillBG, true)
		curX++
	}
	if curX+4 < width {
		_ = fb.drawButton(curX, 0, width-1, "btn-shell", ui("header.shell_button"), colShellBtnFG, colShellBtnBG, true, HitButton)
	}

	// Row 1: full-width filter input.
	fb.c.fillRect(0, 1, width, 2, colNarrowHeaderBG)
	filterFocused := fb.st.FocusedArea == "filter" && fb.st.Modal == ModalNone
	fb.drawInputBox(1, 1, width-1, fb.st.FilterQuery, ui("header.filter_placeholder"), fb.st.FilterCursor, filterFocused, "#0e1116", colFilterFocusBG, HitFilter, "filter")

	y := 2
	// Tab bar (2 rows: tabs + divider) unless sessions subview is open.
	if !fb.st.SessionsOpen && height >= 6 {
		fb.renderNarrowTabs(0, y, width, winCount, bellCount)
		fb.c.drawHLine(0, width, y+1, colTabBarBorder, colNarrowBG)
		y += 2
	}

	footerY := height - 1
	paneY1 := height
	if height >= 5 {
		fb.renderFooter(0, footerY, width, colNarrowHeaderBG)
		paneY1 = footerY
	}
	if paneY1-y < 3 {
		return
	}

	// Boxed active pane.
	activeSection := fb.st.ActiveTab
	if activeSection == "" {
		activeSection = "running"
	}
	if fb.st.SessionsOpen {
		activeSection = "sessions"
	}
	paneFocused := fb.st.FocusedArea == activeSection
	borderFG := colNarrowBorder
	if paneFocused {
		borderFG = colNarrowFocusBdr
	}
	fb.c.fillRect(0, y, width, paneY1, colNarrowPaneBG)
	fb.c.drawBox(0, y, width, paneY1, borderFG, colNarrowPaneBG)

	px0, py0, px1, py1 := 1, y+1, width-1, paneY1-1
	if px1 <= px0 || py1 <= py0 {
		return
	}

	switch activeSection {
	case "sessions":
		fb.renderSessionsPane(px0, py0, px1, py1, true)
	case "recent":
		fb.renderRecentPane(px0, py0, px1, py1, true)
	case "dirs":
		fb.renderDirsPane(px0, py0, px1, py1, true)
	case "tools":
		fb.renderToolsPane(px0, py0, px1, py1, true)
	default:
		fb.renderRunningPane(px0, py0, px1, py1, true)
	}
}

func (fb *frameBuilder) renderNarrowTabs(x0, y, x1, winCount, bellCount int) {
	fb.c.fillRect(x0, y, x1, y+1, colTabBarBG)
	bellTag := ""
	if bellCount > 0 {
		bellTag = ui("tab.running_bell", "count", strconv.Itoa(bellCount))
	}
	tabs := []struct {
		key   string
		id    string
		label string
		bell  bool
	}{
		{"running", "tab-running", ui("tab.running", "count", strconv.Itoa(winCount), "bell", bellTag), bellCount > 0},
		{"recent", "tab-recent", ui("tab.recent"), false},
		{"dirs", "tab-dirs", ui("tab.dirs"), false},
		{"tools", "tab-tools", ui("tab.tools"), false},
	}

	totalW := x1 - x0
	curX := x0
	activeTab := fb.st.ActiveTab
	if activeTab == "" {
		activeTab = "running"
	}
	for i, tab := range tabs {
		segW := totalW / len(tabs)
		if i == len(tabs)-1 {
			segW = x1 - curX
		}
		if segW <= 0 {
			continue
		}
		active := tab.key == activeTab
		bg := colTabBarBG
		fg := "#8b949e"
		bold := false
		switch {
		case active && tab.bell:
			bg = colTabBellActiveBG
			fg = colTabBellActiveFG
			bold = true
		case active:
			bg = colTabActiveBG
			fg = colTabActiveFG
			bold = true
		case tab.bell:
			fg = colTabBellFG
			bold = true
		}
		fb.c.fillRect(curX, y, curX+segW, y+1, bg)
		lbl := truncateText(tab.label, segW)
		lw := displayWidth(lbl)
		padL := (segW - lw) / 2
		fb.c.drawText(curX+padL, y, curX+segW, lbl, cellStyle{fg: fg, bg: bg, bold: bold})
		fb.addHit(HitRect{X0: curX, Y0: y, X1: curX + segW, Y1: y + 1, Kind: HitButton, ID: tab.id})
		curX += segW
	}
}

func (fb *frameBuilder) renderPaneHeader(x0, y, x1 int, title, hint string, focused, narrow bool, extraBtnID, extraBtnLabel string) {
	hdrBG := colFrameBG
	titleFG := colPaneTitleFG
	if narrow {
		hdrBG = colNarrowPaneHdrBG
		titleFG = "#c9d1d9"
	}
	if focused {
		titleFG = colPaneTitleFocus
	}
	fb.c.fillRect(x0, y, x1, y+1, hdrBG)

	pad := 1
	if !narrow {
		pad = 2
	}
	rightBound := x1 - pad
	if extraBtnID != "" && extraBtnLabel != "" {
		btnW := displayWidth(" " + extraBtnLabel + " ")
		if rightBound-btnW > x0+pad+6 {
			bx0 := rightBound - btnW
			fb.drawButton(bx0, y, rightBound, extraBtnID, extraBtnLabel, colShellBtnFG, colShellBtnBG, false, HitButton)
			rightBound = bx0 - 1
		}
	}

	curX := x0 + pad
	curX = fb.c.drawText(curX, y, rightBound, title, cellStyle{fg: titleFG, bg: hdrBG, bold: true})
	if hint != "" && curX+2 < rightBound {
		availHint := rightBound - (curX + 1)
		hText := truncateText(hint, availHint)
		hw := displayWidth(hText)
		hx := rightBound - hw
		if hx > curX {
			fb.c.drawText(hx, y, rightBound, hText, cellStyle{fg: colPaneHintFG, bg: hdrBG})
		}
	}
}

func (fb *frameBuilder) renderRunningPane(x0, y0, x1, y1 int, narrow bool) {
	if y1 <= y0 {
		return
	}
	focused := fb.st.FocusedArea == "running"
	title := ui("pane.running_title_count", "count", strconv.Itoa(len(fb.st.Windows)))
	hint := ui("pane.running_hint")
	compactID, compactLabel := "", ""
	if hasWindowIndexGap(fb.st.Windows) {
		compactID = "btn-compact"
		compactLabel = ui("button.compact_windows")
	}
	fb.renderPaneHeader(x0, y0, x1, title, hint, focused, narrow, compactID, compactLabel)
	fb.renderList("running", x0, y0+1, x1, y1, focused, narrow, narrow)
}

func (fb *frameBuilder) renderToolsPane(x0, y0, x1, y1 int, narrow bool) {
	if y1 <= y0 {
		return
	}
	focused := fb.st.FocusedArea == "tools"
	fb.renderPaneHeader(x0, y0, x1, ui("pane.tools_title"), ui("pane.tools_hint"), focused, narrow, "", "")
	fb.renderList("tools", x0, y0+1, x1, y1, focused, narrow, false)
}

func (fb *frameBuilder) renderRecentPane(x0, y0, x1, y1 int, narrow bool) {
	if y1 <= y0 {
		return
	}
	focused := fb.st.FocusedArea == "recent"
	title := ui("pane.recent_title_count", "count", strconv.Itoa(len(fb.st.Projects)))
	fb.renderPaneHeader(x0, y0, x1, title, ui("pane.recent_hint"), focused, narrow, "", "")
	fb.renderList("recent", x0, y0+1, x1, y1, focused, narrow, false)
}

func (fb *frameBuilder) renderDirsPane(x0, y0, x1, y1 int, narrow bool) {
	if y1 <= y0 {
		return
	}
	focused := fb.st.FocusedArea == "dirs"
	pathText := shortPath(fb.st.BrowseDir, "")
	fb.renderPaneHeader(x0, y0, x1, ui("pane.dirs_title"), pathText, focused, narrow, "", "")

	listY0 := y0 + 1
	if listY0 < y1 {
		barBG := colFrameBG
		pad := 2
		if narrow {
			barBG = "#181b22"
			pad = 1
		}
		fb.c.fillRect(x0, listY0, x1, listY0+1, barBG)
		curX := x0 + pad
		btns := []struct {
			id, label, fg, bg string
			bold              bool
		}{
			{"btn-mkdir", ui("button.dir_mkdir"), colBtnMkdirFG, colBtnMkdirBG, true},
			{"btn-new", ui("button.dir_new"), colBtnNewFG, colBtnNewBG, false},
			{"btn-history", ui("button.dir_history"), colBtnFG, colBtnBG, false},
			{"btn-direct", ui("button.dir_direct"), colBtnDirectFG, colBtnDirectBG, false},
			{"btn-home", ui("button.dir_home"), colBtnFG, colBtnBG, false},
			{"btn-root", ui("button.dir_root"), colBtnFG, colBtnBG, false},
		}
		for _, b := range btns {
			if curX+3 > x1-1 {
				break
			}
			curX = fb.drawButton(curX, listY0, x1-1, b.id, b.label, b.fg, b.bg, b.bold, HitButton)
			curX++
		}
		listY0++
		if narrow && listY0 < y1 {
			fb.c.drawHLine(x0, x1, listY0, "#232833", colNarrowPaneBG)
			listY0++
		}
	}

	fb.renderList("dirs", x0, listY0, x1, y1, focused, narrow, false)
}

func (fb *frameBuilder) renderSessionsPane(x0, y0, x1, y1 int, narrow bool) {
	if y1 <= y0 {
		return
	}
	focused := fb.st.FocusedArea == "sessions"
	hdrBG := colFrameBG
	if narrow {
		hdrBG = colNarrowPaneHdrBG
	}
	fb.c.fillRect(x0, y0, x1, y0+1, hdrBG)

	curX := x0 + 1
	curX = fb.drawButton(curX, y0, x1-1, "btn-back", ui("button.back"), "#c9d1d9", colBtnBG, false, HitButton)
	curX++

	// Right-aligned action buttons: btn-sess-direct and btn-sess-new.
	rightX := x1 - 1
	newLbl := ui("button.sessions_new")
	newW := displayWidth(" " + newLbl + " ")
	if rightX-newW > curX+4 {
		bx := rightX - newW
		fb.drawButton(bx, y0, rightX, "btn-sess-new", newLbl, colBtnSessNewFG, colBtnSessNewBG, false, HitButton)
		rightX = bx - 1
	}
	dirLbl := ui("button.sessions_direct")
	dirW := displayWidth(" " + dirLbl + " ")
	if rightX-dirW > curX+4 {
		bx := rightX - dirW
		fb.drawButton(bx, y0, rightX, "btn-sess-direct", dirLbl, colBtnDirectFG, colBtnDirectBG, false, HitButton)
		rightX = bx - 1
	}

	dirname := pathBasename(fb.st.SessionsDir)
	if dirname == "" {
		dirname = fb.st.SessionsDir
	}
	var title string
	if fb.st.SessionsLoading {
		title = ui("pane.sessions_loading_dir", "dirname", dirname)
	} else if dirname != "" {
		title = ui("pane.sessions_title_dir", "dirname", dirname)
	} else {
		title = ui("pane.sessions_title")
	}
	if rightX > curX {
		fb.c.drawText(curX, y0, rightX, truncateText(title, rightX-curX), cellStyle{fg: colBrandFG, bg: hdrBG, bold: true})
	}

	listY0 := y0 + 1
	if listY0 < y1 {
		fb.c.drawHLine(x0, x1, listY0, "#232a36", colFrameBG)
		listY0++
	}
	fb.renderList("sessions", x0, listY0, x1, y1, focused, narrow, narrow)
}

func (fb *frameBuilder) renderList(section string, x0, y0, x1, y1 int, focused, narrow, twoLine bool) {
	if y1 <= y0 || x1 <= x0 {
		fb.listRects[section] = [4]int{x0, y0, x1, y1}
		fb.listHeight[section] = 0
		return
	}
	fb.listRects[section] = [4]int{x0, y0, x1, y1}

	rowLines := 1
	if twoLine {
		rowLines = 2
	}
	availH := y1 - y0
	visibleRows := availH / rowLines
	if visibleRows < 1 {
		visibleRows = 1
		rowLines = 1
	}
	fb.listHeight[section] = visibleRows

	lv := fb.listState(section)
	rows := lv.Rows
	if len(rows) == 0 {
		return
	}

	scroll := lv.Scroll
	if scroll < 0 {
		scroll = 0
	}
	if scroll >= len(rows) {
		scroll = len(rows) - 1
	}

	baseBG := colFrameBG
	if narrow {
		baseBG = colNarrowPaneBG
	}

	// Reserve 1 right column for subtle scrollbar when overflowing.
	hasScrollbar := len(rows) > visibleRows && (x1-x0) > 10
	contentX1 := x1 - 1
	if hasScrollbar {
		contentX1 = x1 - 2
	}
	contentX0 := x0 + 1
	if narrow {
		contentX0 = x0
	}
	if contentX1 <= contentX0 {
		contentX0 = x0
		contentX1 = x1
	}

	y := y0
	for i := scroll; i < len(rows) && y < y1; i++ {
		row := rows[i]
		linesForThis := rowLines
		if row.Kind == "EMPTY" || row.Kind == "WARN" || len(row.Aux) == 0 {
			linesForThis = 1
		}
		if y+linesForThis > y1 {
			linesForThis = y1 - y
		}

		highlighted := i == lv.Index && row.Selectable
		rowBG := baseBG
		accentChar := " "
		accentFG := ""
		switch {
		case row.Bell && highlighted && focused:
			rowBG = colRowBellFocusBG
			accentChar = "▎"
			accentFG = colRowBellFocusAcc
		case row.Bell:
			rowBG = colRowBellBG
			accentChar = "▎"
			accentFG = colRowBellAcc
		case highlighted && focused:
			rowBG = colRowFocusBG
			accentChar = "▎"
			accentFG = colRowFocusAccent
		case highlighted && !focused:
			rowBG = colRowUnfocusBG
			accentChar = "▎"
			accentFG = colRowUnfocusAcc
		}

		fb.c.fillRect(contentX0, y, contentX1, y+linesForThis, rowBG)
		for ly := 0; ly < linesForThis; ly++ {
			fb.c.setSingle(contentX0, y+ly, accentChar, cellStyle{fg: accentFG, bg: rowBG})
		}

		textX0 := contentX0 + 1
		textX1 := contentX1 - 1
		if textX1 <= textX0 {
			textX1 = contentX1
		}

		if linesForThis >= 2 && len(row.Aux) > 0 {
			fb.c.drawSpans(textX0, y, textX1, row.Main, rowBG, true)
			fb.c.drawSpans(textX0+2, y+1, textX1, row.Aux, rowBG, true)
		} else if len(row.Aux) > 0 {
			avail := textX1 - textX0
			auxW := spansWidth(row.Aux)
			maxAux := avail * 52 / 100
			if maxAux < 6 {
				maxAux = avail / 2
			}
			if auxW > maxAux {
				auxW = maxAux
			}
			if auxW > 0 && avail > auxW+6 {
				mainEnd := textX1 - auxW - 2
				fb.c.drawSpans(textX0, y, mainEnd, row.Main, rowBG, true)
				fb.c.drawSpans(textX1-auxW, y, textX1, row.Aux, rowBG, true)
			} else {
				fb.c.drawSpans(textX0, y, textX1, row.Main, rowBG, true)
			}
		} else {
			fb.c.drawSpans(textX0, y, textX1, row.Main, rowBG, true)
		}

		if row.Selectable {
			fb.addHit(HitRect{
				X0:      contentX0,
				Y0:      y,
				X1:      contentX1,
				Y1:      y + linesForThis,
				Kind:    HitListRow,
				Section: section,
				RowIdx:  i,
			})
		}
		y += linesForThis
	}

	if hasScrollbar && availH > 0 {
		sbX := x1 - 1
		thumbH := availH * visibleRows / len(rows)
		if thumbH < 1 {
			thumbH = 1
		}
		if thumbH > availH {
			thumbH = availH
		}
		maxScroll := len(rows) - visibleRows
		thumbTop := 0
		if maxScroll > 0 {
			thumbTop = scroll * (availH - thumbH) / maxScroll
		}
		for sy := 0; sy < availH; sy++ {
			ch := "│"
			fg := "#232a36"
			if sy >= thumbTop && sy < thumbTop+thumbH {
				ch = "┃"
				fg = "#485468"
			}
			fb.c.setSingle(sbX, y0+sy, ch, cellStyle{fg: fg, bg: baseBG})
		}
	}
}

func (fb *frameBuilder) renderFooter(x0, y, x1 int, bg string) {
	fb.c.fillRect(x0, y, x1, y+1, bg)
	// Footer safety: NEVER include x / Ctrl+X / Esc / Ctrl+Q in footer.
	items := []struct {
		key  string
		desc string
	}{
		{"/", ui("binding.filter")},
		{"Tab", ui("binding.cycle_pane")},
		{"n", ui("binding.new_session")},
		{"m", ui("binding.mkdir")},
		{"d", ui("binding.direct")},
		{"s", ui("binding.open_shell")},
		{"c", ui("binding.compact")},
		{"r", ui("binding.refresh")},
	}
	curX := x0 + 2
	if fb.narrow {
		curX = x0 + 1
	}
	for _, it := range items {
		needed := displayWidth(it.key) + 1 + displayWidth(it.desc)
		if curX+needed > x1-1 {
			break
		}
		if fb.narrow {
			curX = fb.c.drawText(curX, y, x1-1, " "+it.key+" ", cellStyle{fg: colFooterKeyFG, bg: "#232a36"})
			curX = fb.c.drawText(curX, y, x1-1, " "+it.desc+"  ", cellStyle{fg: "#c9d1d9", bg: bg})
		} else {
			curX = fb.c.drawText(curX, y, x1-1, it.key, cellStyle{fg: colFooterKeyFG, bg: bg, bold: true})
			curX = fb.c.drawText(curX, y, x1-1, " "+it.desc+"   ", cellStyle{fg: colFooterDescFG, bg: bg})
		}
	}
}

func (fb *frameBuilder) renderToast(width, height int) {
	t := fb.st.Toast
	if t == nil || t.Text == "" || width < 10 || height < 4 {
		return
	}
	fg, bg := colToastInfoFG, colToastInfoBG
	switch t.Severity {
	case "warn", "warning":
		fg, bg = colToastWarnFG, colToastWarnBG
	case "error":
		fg, bg = colToastErrFG, colToastErrBG
	}
	maxW := width - 6
	if maxW > 64 {
		maxW = 64
	}
	if maxW < 8 {
		maxW = width - 2
	}
	msg := truncateText(t.Text, maxW-2)
	boxW := displayWidth(msg) + 2
	x1 := width - 3
	if x1 > width {
		x1 = width
	}
	x0 := x1 - boxW
	if x0 < 1 {
		x0 = 1
	}
	y := height - 3
	if y < 1 {
		y = height - 1
	}
	fb.c.fillRect(x0, y, x0+boxW, y+1, bg)
	fb.c.drawText(x0+1, y, x0+boxW-1, msg, cellStyle{fg: fg, bg: bg, bold: true})
}

// ── Modals ───────────────────────────────────────────────────────────────────

func clampModalBox(width, height, wantW, wantH int) (int, int, int, int) {
	w := wantW
	maxW := width - 4
	if maxW < 10 {
		maxW = width
	}
	if w > maxW {
		w = maxW
	}
	if w < 10 && width >= 10 {
		w = 10
	}
	h := wantH
	maxH := height - 2
	if maxH < 5 {
		maxH = height
	}
	if h > maxH {
		h = maxH
	}
	x0 := (width - w) / 2
	y0 := (height - h) / 2
	if x0 < 0 {
		x0 = 0
	}
	if y0 < 0 {
		y0 = 0
	}
	return x0, y0, x0 + w, y0 + h
}

func wrapColumns(s string, maxCols int) []string {
	if maxCols <= 0 || s == "" {
		return nil
	}
	var out []string
	rest := s
	for rest != "" {
		head, tail := takeColumns(rest, maxCols)
		if head == "" {
			break
		}
		out = append(out, head)
		rest = tail
		if len(out) >= 4 {
			break
		}
	}
	return out
}

func (fb *frameBuilder) renderConfirmModal(width, height int) {
	m := fb.st.Confirm
	x0, y0, x1, y1 := clampModalBox(width, height, 58, 10)
	if x1-x0 < 10 || y1-y0 < 5 {
		return
	}
	fb.c.fillRect(x0, y0, x1, y1, colModalBG)
	fb.c.drawBox(x0, y0, x1, y1, colModalBorder, colModalBG)

	ix0, ix1 := x0+2, x1-2
	avail := ix1 - ix0
	y := y0 + 1

	if y < y1-2 {
		fb.c.drawText(ix0, y, ix1, truncateText(m.Title, avail), cellStyle{fg: colBrandFG, bg: colModalBG, bold: true})
		y += 2
	}
	if m.Target != "" && y < y1-2 {
		fb.c.drawText(ix0, y, ix1, truncateText(m.Target, avail), cellStyle{fg: "#f0883e", bg: colModalBG, bold: true})
		y += 2
	}
	for _, line := range wrapColumns(m.Detail, avail) {
		if y >= y1-2 {
			break
		}
		fb.c.drawText(ix0, y, ix1, line, cellStyle{fg: "#8b949e", bg: colModalBG})
		y++
	}

	btnY := y1 - 2
	confirmLabel := m.ConfirmLabel
	if confirmLabel == "" {
		confirmLabel = ui("button.confirm")
	}
	cancelLabel := ui("button.cancel")

	confirmW := displayWidth("  " + confirmLabel + "  ")
	cancelW := displayWidth("  " + cancelLabel + "  ")
	cx1 := ix1
	cx0 := cx1 - confirmW
	kx1 := cx0 - 2
	kx0 := kx1 - cancelW
	if kx0 < ix0 {
		kx0 = ix0
	}

	cancelBG, cancelFG, cancelBold := colModalBtnBG, colTextFG, false
	if m.FocusIdx == 0 {
		cancelBG, cancelFG, cancelBold = colModalBtnFocusBG, "#ffffff", true
	}
	confirmBG, confirmFG, confirmBold := colModalDangerBG, colModalDangerFG, false
	if m.FocusIdx == 1 {
		confirmBG, confirmFG, confirmBold = colModalDangerFoc, "#ffffff", true
	}

	fb.drawButton(kx0, btnY, kx1, "modal-cancel", " "+cancelLabel+" ", cancelFG, cancelBG, cancelBold, HitModalButton)
	fb.drawButton(cx0, btnY, cx1, "modal-confirm", " "+confirmLabel+" ", confirmFG, confirmBG, confirmBold, HitModalButton)
}

func (fb *frameBuilder) renderMkdirModal(width, height int) {
	m := fb.st.Mkdir
	wantH := 9
	if m.Error != "" {
		wantH = 11
	}
	x0, y0, x1, y1 := clampModalBox(width, height, 58, wantH)
	if x1-x0 < 10 || y1-y0 < 5 {
		return
	}
	fb.c.fillRect(x0, y0, x1, y1, colModalBG)
	fb.c.drawBox(x0, y0, x1, y1, colModalBorder, colModalBG)

	ix0, ix1 := x0+2, x1-2
	avail := ix1 - ix0
	y := y0 + 1

	if y < y1-2 {
		fb.c.drawText(ix0, y, ix1, truncateText(ui("mkdir.title"), avail), cellStyle{fg: colBrandFG, bg: colModalBG, bold: true})
		y++
	}
	if y < y1-2 {
		loc := ui("mkdir.location", "path", shortPath(m.ParentDir, ""))
		fb.c.drawText(ix0, y, ix1, truncateText(loc, avail), cellStyle{fg: "#8b949e", bg: colModalBG})
		y += 2
	}
	if y < y1-2 {
		fb.drawInputBox(ix0, y, ix1, m.Input, ui("mkdir.placeholder"), m.Cursor, m.FocusIdx == 0, colModalInputBG, colFilterFocusBG, HitModalInput, "modal-input")
		y += 2
	}
	if m.Error != "" && y < y1-2 {
		fb.c.drawText(ix0, y, ix1, truncateText(m.Error, avail), cellStyle{fg: "#f85149", bg: colModalBG})
	}

	btnY := y1 - 2
	createLabel := ui("button.create")
	cancelLabel := ui("button.cancel")
	createW := displayWidth("  " + createLabel + "  ")
	cancelW := displayWidth("  " + cancelLabel + "  ")
	cx1 := ix1
	cx0 := cx1 - createW
	kx1 := cx0 - 2
	kx0 := kx1 - cancelW
	if kx0 < ix0 {
		kx0 = ix0
	}

	cancelBG, cancelFG, cancelBold := colModalBtnBG, colTextFG, false
	if m.FocusIdx == 1 {
		cancelBG, cancelFG, cancelBold = colModalBtnFocusBG, "#ffffff", true
	}
	createBG, createFG, createBold := colModalCreateBG, colModalCreateFG, false
	if m.FocusIdx == 2 {
		createBG, createFG, createBold = colModalCreateFoc, "#ffffff", true
	}

	fb.drawButton(kx0, btnY, kx1, "modal-cancel", " "+cancelLabel+" ", cancelFG, cancelBG, cancelBold, HitModalButton)
	fb.drawButton(cx0, btnY, cx1, "modal-create", " "+createLabel+" ", createFG, createBG, createBold, HitModalButton)
}

func (fb *frameBuilder) renderDirectModal(width, height int) {
	m := fb.st.Direct
	hasHistory := len(m.Sessions) > 0 || len(m.List.Rows) > 0
	histRows := m.List.Rows
	if len(histRows) == 0 && len(m.Sessions) > 0 {
		histRows = buildDirectSessionRows(m.Sessions)
	}
	wantH := 13
	if hasHistory {
		extra := len(histRows)
		if extra > 8 {
			extra = 8
		}
		if extra < 2 {
			extra = 2
		}
		wantH += extra + 3
	}
	x0, y0, x1, y1 := clampModalBox(width, height, 78, wantH)
	if x1-x0 < 14 || y1-y0 < 8 {
		return
	}
	fb.c.fillRect(x0, y0, x1, y1, colModalBG)
	fb.c.drawBox(x0, y0, x1, y1, colModalDirectBdr, colModalBG)

	ix0, ix1 := x0+2, x1-2
	avail := ix1 - ix0
	y := y0 + 1

	fb.c.drawText(ix0, y, ix1, truncateText(ui("direct.title"), avail), cellStyle{fg: "#f0b754", bg: colModalBG, bold: true})
	y++
	if y < y1-2 {
		loc := ui("direct.location", "path", shortPath(m.TargetDir, ""))
		fb.c.drawText(ix0, y, ix1, truncateText(loc, avail), cellStyle{fg: colTextFG, bg: colModalBG})
		y++
	}
	if y < y1-2 {
		fb.c.drawText(ix0, y, ix1, truncateText(ui("direct.hint"), avail), cellStyle{fg: "#8b949e", bg: colModalBG})
		y += 2
	}

	claudeLabel := ui("direct.claude_new")
	if m.ResumeSID != "" {
		claudeLabel = ui("direct.claude_resume")
	}
	choices := []struct {
		id    string
		label string
	}{
		{"direct-0", "1  " + claudeLabel},
		{"direct-1", "2  ⚡ " + ui("direct.codex_tool")},
		{"direct-2", "3  ⚡ " + ui("direct.agy_tool")},
		{"direct-3", "4  ↻ " + ui("direct.agy_continue_tool")},
		{"direct-4", "5  ↻ " + ui("direct.codex_resume_tool")},
	}

	for idx, ch := range choices {
		if y >= y1-2 {
			break
		}
		bg, fg, bold := colModalBtnBG, colTextFG, false
		if m.FocusIdx == idx {
			bg, fg, bold = colModalDirectFoc, "#ffffff", true
		}
		fb.c.fillRect(ix0, y, ix1, y+1, bg)
		fb.c.drawText(ix0+1, y, ix1-1, truncateText(ch.label, avail-2), cellStyle{fg: fg, bg: bg, bold: bold})
		fb.addHit(HitRect{X0: ix0, Y0: y, X1: ix1, Y1: y + 1, Kind: HitModalButton, ID: ch.id})
		y++
	}

	btnY := y1 - 2
	if len(histRows) > 0 && y+2 < btnY {
		y++
		fb.c.drawText(ix0, y, ix1, truncateText(ui("direct.history_heading"), avail), cellStyle{fg: "#d29922", bg: colModalBG, bold: true})
		y++
		listY0 := y
		listY1 := btnY - 1
		if listY1 > listY0 {
			fb.c.fillRect(ix0, listY0, ix1, listY1, colDirectListBG)
			listFocused := m.FocusIdx == 5
			scroll := m.List.Scroll
			if scroll < 0 {
				scroll = 0
			}
			if scroll >= len(histRows) {
				scroll = len(histRows) - 1
			}
			fb.listRects["direct-history"] = [4]int{ix0, listY0, ix1, listY1}
			fb.listHeight["direct-history"] = listY1 - listY0

			for rowY, i := listY0, scroll; rowY < listY1 && i < len(histRows); rowY, i = rowY+1, i+1 {
				row := histRows[i]
				highlighted := i == m.List.Index
				rbg := colDirectListBG
				acc := " "
				accFG := ""
				if highlighted && listFocused {
					rbg = colModalDirectFoc
					acc = "▎"
					accFG = "#f0b754"
				} else if highlighted {
					rbg = colRowUnfocusBG
					acc = "▎"
					accFG = "#41587a"
				}
				fb.c.fillRect(ix0, rowY, ix1, rowY+1, rbg)
				fb.c.setSingle(ix0, rowY, acc, cellStyle{fg: accFG, bg: rbg})
				tx0, tx1 := ix0+1, ix1-1
				rowAvail := tx1 - tx0
				auxW := spansWidth(row.Aux)
				if auxW > rowAvail/2 {
					auxW = rowAvail / 2
				}
				if auxW > 0 && rowAvail > auxW+6 {
					fb.c.drawSpans(tx0, rowY, tx1-auxW-2, row.Main, rbg, true)
					fb.c.drawSpans(tx1-auxW, rowY, tx1, row.Aux, rbg, true)
				} else {
					fb.c.drawSpans(tx0, rowY, tx1, row.Main, rbg, true)
				}
				fb.addHit(HitRect{
					X0:      ix0,
					Y0:      rowY,
					X1:      ix1,
					Y1:      rowY + 1,
					Kind:    HitModalListRow,
					ID:      "direct-history",
					Section: "direct-history",
					RowIdx:  i,
				})
			}
		}
	}

	cancelLabel := ui("button.cancel")
	cancelW := displayWidth("  " + cancelLabel + "  ")
	kx1 := ix1
	kx0 := kx1 - cancelW
	if kx0 < ix0 {
		kx0 = ix0
	}
	cancelBG, cancelFG, cancelBold := colModalBtnBG, colTextFG, false
	if m.FocusIdx == 6 {
		cancelBG, cancelFG, cancelBold = colModalBtnFocusBG, "#ffffff", true
	}
	fb.drawButton(kx0, btnY, kx1, "direct-cancel", " "+cancelLabel+" ", cancelFG, cancelBG, cancelBold, HitModalButton)
}
