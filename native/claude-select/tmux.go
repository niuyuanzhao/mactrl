// Tmux adapter, window/name management, popup launching, and --action dispatch.
package main

import (
	"bytes"
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"
)

var (
	windowFields = []string{
		"#{window_index}",
		"#{window_name}",
		"#{@proj}",
		"#{@sid}",
		"#{window_bell_flag}",
		"#{window_active}",
		"#{@launcher}",
		"#{@tool}",
	}
	syncFields = []string{
		"#{window_index}",
		"#{@sid}",
		"#{window_name}",
		"#{@proj}",
		"#{@a0}",
		"#{@a1}",
		"#{@i0}",
		"#{@i1}",
		"#{@tmt}",
		"#{@tool}",
	}
	popupEnvKeys = []string{
		socketPathEnv,
		"CLAUDE_SELECT_TMUX_SOCK",
		"CLAUDE_SELECT_UI",
		"CLAUDE_SELECT_SELF",
		"CLAUDE_SELECT_TOOLS_FILE",
		"CLAUDE_SELECT_REPO",
		"CLAUDE_SELECT_TMUX_CONF",
		"CLAUDE_CONFIG_DIR",
		"CLAUDE_SELECT_PYTHON",
		"CLAUDE_SELECT_TEST_SHELL",
		"MPCLAUDE_STATE_DIR",
		"MACTRL_STATE_DIR",
		"MP_PYTHON",
		"HOME",
	}

	slugUnsafeRe = regexp.MustCompile(`[^A-Za-z0-9_-]`)
)

const (
	claimCandidates = 3
	toolScript      = `REPO=$1 _cs_name=$2 _cs_dir=$3 _cs_cmd=$4 _cs_fmt=$5; shift 5; ` +
		`cd "$_cs_dir" && { unset COLUMNS LINES; eval "$_cs_cmd"; } || ` +
		`{ printf "$_cs_fmt" "$_cs_name" "$?"; read -r _cs_junk; }`
)

// ExecFunc abstracts execv for testing fallback display-popup without replacing the test process.
type ExecFunc func(binary string, argv []string, envv []string) error

var defaultExecFunc ExecFunc = syscall.Exec

// NewSelectTmux creates a validated SelectTmux client bound to either a socket path (-S) or socket name (-L).
func NewSelectTmux(tmuxBin, socketName, socketPath string, runner RunnerFunc) (*SelectTmux, error) {
	if tmuxBin == "" || strings.HasPrefix(tmuxBin, "-") || hasControlChars(tmuxBin) {
		return nil, errors.New("tmux binary must be a nonempty path without control characters")
	}
	if socketPath != "" {
		if !filepath.IsAbs(socketPath) || hasControlChars(socketPath) {
			return nil, errors.New("tmux socket path must be absolute without control characters")
		}
	} else {
		if socketName == "" {
			socketName = defaultSocket
		}
		if !validSocketName(socketName) {
			return nil, errors.New("tmux socket name must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}")
		}
	}
	t := &SelectTmux{
		TmuxBin:    tmuxBin,
		SocketName: socketName,
		SocketPath: socketPath,
		Timeout:    tmuxTimeout,
	}
	if runner != nil {
		t.Runner = runner
	} else {
		t.Runner = func(argv []string) ProcResult {
			return runExecWithTimeout(argv, t.Timeout)
		}
	}
	return t, nil
}

func runExecWithTimeout(argv []string, timeout time.Duration) ProcResult {
	if len(argv) == 0 {
		return ProcResult{ReturnCode: 127}
	}
	if timeout <= 0 {
		timeout = tmuxTimeout
	}
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()

	cmd := exec.CommandContext(ctx, argv[0], argv[1:]...)
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	err := cmd.Run()

	res := ProcResult{
		Argv:   append([]string(nil), argv...),
		Stdout: stdout.Bytes(),
		Stderr: stderr.Bytes(),
	}
	if err == nil {
		res.ReturnCode = 0
		return res
	}
	if errors.Is(ctx.Err(), context.DeadlineExceeded) {
		res.TimedOut = true
		res.ReturnCode = 124
		return res
	}
	var exitErr *exec.ExitError
	if errors.As(err, &exitErr) {
		res.ReturnCode = exitErr.ExitCode()
		return res
	}
	res.ReturnCode = 127
	if len(res.Stderr) == 0 {
		res.Stderr = []byte(err.Error())
	}
	return res
}

// escapeTmuxArg rejects NUL bytes and escapes a trailing ';' so tmux never interprets it as a command separator.
func escapeTmuxArg(value string) (string, error) {
	if strings.ContainsRune(value, 0) {
		return "", errors.New("tmux argument must not contain NUL bytes")
	}
	if value == ";" || strings.HasSuffix(value, ";") {
		return value[:len(value)-1] + `\;`, nil
	}
	return value, nil
}

func (t *SelectTmux) baseArgv() []string {
	if t.SocketPath != "" {
		return []string{t.TmuxBin, "-S", t.SocketPath}
	}
	return []string{t.TmuxBin, "-L", t.SocketName}
}

// Argv builds the full tmux argv with server selection and escaped arguments.
func (t *SelectTmux) Argv(args ...string) ([]string, error) {
	base := t.baseArgv()
	out := make([]string, 0, len(base)+len(args))
	out = append(out, base...)
	for _, a := range args {
		esc, err := escapeTmuxArg(a)
		if err != nil {
			return nil, err
		}
		out = append(out, esc)
	}
	return out, nil
}

// Run executes one tmux command and returns its ProcResult.
func (t *SelectTmux) Run(args ...string) ProcResult {
	argv, err := t.Argv(args...)
	if err != nil {
		return ProcResult{ReturnCode: 127, Stderr: []byte(err.Error())}
	}
	if t.Runner != nil {
		return t.Runner(argv)
	}
	return runExecWithTimeout(argv, t.Timeout)
}

// runChained executes multiple tmux commands in a single tmux IPC invocation joined by ";".
func (t *SelectTmux) runChained(cmds ...[]string) ProcResult {
	if len(cmds) == 0 {
		return ProcResult{ReturnCode: 0}
	}
	base := t.baseArgv()
	argv := make([]string, 0, len(base)+len(cmds)*6)
	argv = append(argv, base...)
	for i, cmd := range cmds {
		if i > 0 {
			argv = append(argv, ";")
		}
		for _, a := range cmd {
			esc, err := escapeTmuxArg(a)
			if err != nil {
				return ProcResult{ReturnCode: 127, Stderr: []byte(err.Error())}
			}
			argv = append(argv, esc)
		}
	}
	if t.Runner != nil {
		return t.Runner(argv)
	}
	return runExecWithTimeout(argv, t.Timeout)
}

// Out runs a tmux command and returns (stdout, true) iff it succeeded without timing out.
func (t *SelectTmux) Out(args ...string) (string, bool) {
	res := t.Run(args...)
	if res.TimedOut || res.ReturnCode != 0 {
		return "", false
	}
	return string(res.Stdout), true
}

// OK runs a tmux command and returns true iff it exited 0 without timing out.
func (t *SelectTmux) OK(args ...string) bool {
	res := t.Run(args...)
	return !res.TimedOut && res.ReturnCode == 0
}

func (c *SelectContext) envLookup(key string) string {
	if c.Env != nil {
		if v, ok := c.Env[key]; ok {
			return v
		}
	}
	return os.Getenv(key)
}

// selfCommand returns the argv that re-invokes claude-select with args.
func (c *SelectContext) selfCommand(args ...string) []string {
	out := make([]string, 0, len(c.SelfArgv)+len(args))
	out = append(out, c.SelfArgv...)
	out = append(out, args...)
	return out
}

// spawnEnvArgs returns tmux -e flags pinning MP_PYTHON when set without control characters.
func (c *SelectContext) spawnEnvArgs() []string {
	py := ""
	if c.Env != nil {
		py = c.Env["MP_PYTHON"]
	}
	if py == "" {
		py = os.Getenv("MP_PYTHON")
	}
	if py != "" && !hasControlChars(py) {
		return []string{"-e", "MP_PYTHON=" + py}
	}
	return nil
}

// clientSession returns the session name attached to client, pane, or the current tmux context.
func (c *SelectContext) clientSession(client, pane string) string {
	var text string
	var ok bool
	switch {
	case client != "":
		if !validClient(client) {
			return ""
		}
		text, ok = c.Tmux.Out("display-message", "-t", client, "-p", "#{session_name}")
	case pane != "":
		if !validPaneID(pane) {
			return ""
		}
		text, ok = c.Tmux.Out("display-message", "-t", pane, "-p", "#{session_name}")
	default:
		text, ok = c.Tmux.Out("display-message", "-p", "#{session_name}")
	}
	if !ok {
		return ""
	}
	return strings.TrimSpace(text)
}

// closeMenuPanes kills every @menu_pane=1 pane in session; returns true if at least one closed.
func (c *SelectContext) closeMenuPanes(session string) bool {
	target := session
	if target == "" {
		target = c.Session
	}
	listing, ok := c.Tmux.Out("list-panes", "-s", "-t", "="+target, "-F", "#{pane_id}\t#{@menu_pane}")
	if !ok || listing == "" {
		return false
	}
	closed := false
	for _, line := range splitLines(listing) {
		paneID, flag, _ := strings.Cut(line, "\t")
		if flag == "1" && validPaneID(paneID) && c.Tmux.OK("kill-pane", "-t", paneID) {
			closed = true
		}
	}
	return closed
}

func splitLines(s string) []string {
	if s == "" {
		return nil
	}
	s = strings.ReplaceAll(s, "\r\n", "\n")
	raw := strings.Split(s, "\n")
	if len(raw) > 0 && raw[len(raw)-1] == "" {
		raw = raw[:len(raw)-1]
	}
	return raw
}

func padSplit(line, sep string, width int) []string {
	parts := strings.Split(line, sep)
	if len(parts) >= width {
		return parts[:width]
	}
	out := make([]string, width)
	copy(out, parts)
	return out
}

// windowTable returns list-windows rows for the code session split into len(fields) columns.
func windowTable(ctx *SelectContext, fields []string) [][]string {
	text, ok := ctx.Tmux.Out("list-windows", "-t", "="+ctx.Session+":", "-F", strings.Join(fields, "\t"))
	if !ok || text == "" {
		return nil
	}
	width := len(fields)
	var rows [][]string
	for _, line := range splitLines(text) {
		if line == "" {
			continue
		}
		rows = append(rows, padSplit(line, "\t", width))
	}
	return rows
}

// listWindows returns work windows (excluding @launcher=1 and legacy menu windows) with resolved titles.
func listWindows(ctx *SelectContext, resolver *TitleResolver) []WindowInfo {
	rows := windowTable(ctx, windowFields)
	if len(rows) == 0 {
		return nil
	}
	if resolver == nil {
		resolver = newTitleResolver(ctx.ClaudeDir)
	}
	windows := make([]WindowInfo, 0, len(rows))
	for _, r := range rows {
		idx := strings.TrimSpace(r[0])
		name := r[1]
		proj := strings.TrimSpace(r[2])
		sid := strings.TrimSpace(r[3])
		bell := strings.TrimSpace(r[4]) == "1"
		active := strings.TrimSpace(r[5]) == "1"
		launcher := strings.TrimSpace(r[6])
		tool := strings.TrimSpace(r[7])
		if launcher == "1" || (name == "menu" && proj == "" && tool == "") {
			continue
		}
		title := name
		if sid != "" {
			title = resolver.resolve(sid, name)
		}
		if title == "" {
			title = name
		}
		windows = append(windows, WindowInfo{
			Index:  idx,
			Name:   name,
			Proj:   proj,
			SID:    sid,
			Bell:   bell,
			Active: active,
			Title:  title,
			Tool:   tool,
		})
	}
	return windows
}

// openSessionWindowModes maps open @sid and @direct_sid values to their OpenWindowTag.
func openSessionWindowModes(ctx *SelectContext) map[string]OpenWindowTag {
	found := make(map[string]OpenWindowTag)
	rows := windowTable(ctx, []string{"#{window_index}", "#{@sid}", "#{@direct_sid}", "#{@tool}", "#{@proj}"})
	for _, r := range rows {
		idx := strings.TrimSpace(r[0])
		sid := strings.TrimSpace(r[1])
		directSID := strings.TrimSpace(r[2])
		tool := strings.TrimSpace(r[3])
		proj := strings.TrimSpace(r[4])
		mode := windowClientMode(tool, proj, sid)
		if sid != "" {
			if _, exists := found[sid]; !exists {
				found[sid] = OpenWindowTag{Index: idx, Mode: mode}
			}
		}
		if directSID != "" {
			if _, exists := found[directSID]; !exists {
				found[directSID] = OpenWindowTag{Index: idx, Mode: mode}
			}
		}
	}
	return found
}

func slugOf(path string) string {
	base := filepath.Base(path)
	if path == "" {
		base = ""
	}
	clean := slugUnsafeRe.ReplaceAllString(base, "_")
	if len(clean) > 30 {
		return clean[:30]
	}
	return clean
}

func claimTitle(resolver *TitleResolver, proj string, taken map[string]bool) (title, sid, tmt string) {
	transcripts := resolver.projectTranscripts(proj)
	if len(transcripts) > claimCandidates {
		transcripts = transcripts[:claimCandidates]
	}
	for _, transcript := range transcripts {
		base := filepath.Base(transcript)
		if len(base) <= 6 {
			continue
		}
		candSID := base[:len(base)-6]
		if taken[candSID] {
			continue
		}
		t, _ := resolver.sessionTitle(transcript, candSID)
		if t != "" {
			_, tok, ok := resolver.gate(candSID)
			if !ok {
				tok = ""
			}
			return t, candSID, tok
		}
	}
	return "", "", ""
}

// planNameUpdates computes window rename and @a0/@a1/@i0/@i1/@sid/@tmt updates from syncFields rows.
func planNameUpdates(rows [][]string, resolver *TitleResolver) [][]string {
	taken := make(map[string]bool, len(rows))
	for _, r := range rows {
		if len(r) > 1 && r[1] != "" {
			taken[r[1]] = true
		}
	}
	var updates [][]string
	for _, raw := range rows {
		r := make([]string, 10)
		copy(r, raw)
		idx, sid, name, proj := r[0], r[1], r[2], r[3]
		a0Old, a1Old, i0Old, i1Old, tmt, tool := r[4], r[5], r[6], r[7], r[8], r[9]

		if tool != "" && tool != "direct-claude" {
			if name != "" && (a0Old == "" || a1Old == "" || i0Old == "" || i1Old == "") {
				want := windowLabel(name)
				if want != "" {
					a0, a1, i0, i1, _ := splitHalves(want)
					keys := [4]string{"@a0", "@a1", "@i0", "@i1"}
					vals := [4]string{a0, a1, i0, i1}
					olds := [4]string{a0Old, a1Old, i0Old, i1Old}
					for j := 0; j < 4; j++ {
						if vals[j] != olds[j] {
							updates = append(updates, []string{"setopt", idx, keys[j], vals[j]})
						}
					}
				}
			}
			continue
		}

		var title, setSID, newTMT string
		if sid != "" {
			transcript, tok, ok := resolver.gate(sid)
			if !ok {
				continue
			}
			if tok == tmt {
				continue
			}
			newTMT = tok
			title, _ = resolver.sessionTitle(transcript, sid)
		} else if proj != "" && isDir(proj) {
			slug := slugOf(proj)
			if slug != "" && strings.Contains(name, slug) {
				title, setSID, newTMT = claimTitle(resolver, proj, taken)
			}
		}
		if title == "" {
			continue
		}
		want := windowLabel(title)
		if want == "" {
			continue
		}
		a0, a1, i0, i1, _ := splitHalves(want)
		if want != name {
			updates = append(updates, []string{"rename", idx, want})
		}
		keys := [4]string{"@a0", "@a1", "@i0", "@i1"}
		vals := [4]string{a0, a1, i0, i1}
		olds := [4]string{a0Old, a1Old, i0Old, i1Old}
		for j := 0; j < 4; j++ {
			if vals[j] != olds[j] {
				updates = append(updates, []string{"setopt", idx, keys[j], vals[j]})
			}
		}
		if setSID != "" && setSID != sid {
			taken[setSID] = true
			updates = append(updates, []string{"setsid", idx, setSID})
		}
		if newTMT != "" && newTMT != tmt {
			updates = append(updates, []string{"setopt", idx, "@tmt", newTMT})
		}
	}
	return updates
}

// syncNames copies session titles onto code window names and tab halves, returning the count of applied updates.
func syncNames(ctx *SelectContext, resolver *TitleResolver) int {
	rows := windowTable(ctx, syncFields)
	if len(rows) == 0 {
		return 0
	}
	type meta struct {
		proj string
		tool string
	}
	rowMeta := make(map[string]meta, len(rows))
	for _, r := range rows {
		if len(r) > 3 {
			tool := ""
			if len(r) > 9 {
				tool = r[9]
			}
			rowMeta[r[0]] = meta{proj: r[3], tool: tool}
		}
	}
	if resolver == nil {
		resolver = newTitleResolver(ctx.ClaudeDir)
	}
	applied := 0
	for _, upd := range planNameUpdates(rows, resolver) {
		if len(upd) < 3 || !validWindowIndex(upd[1]) {
			continue
		}
		target := "=" + ctx.Session + ":" + upd[1]
		var ok bool
		switch upd[0] {
		case "rename":
			ok = ctx.Tmux.OK("rename-window", "-t", target, "--", upd[2])
		case "setsid":
			ok = ctx.Tmux.OK("set-option", "-w", "-t", target, "--", "@sid", upd[2])
			if ok {
				if m, exists := rowMeta[upd[1]]; exists {
					mode := "claude-gw"
					if m.tool == "direct-claude" {
						mode = "claude-direct"
					}
					recordLaunchMode(ctx.StateDir, mode, m.proj, upd[2])
				}
			}
		default:
			if len(upd) >= 4 {
				ok = ctx.Tmux.OK("set-option", "-w", "-t", target, "--", upd[2], upd[3])
			}
		}
		if ok {
			applied++
		}
	}
	return applied
}

func uniqueWindowName(ctx *SelectContext, base string) string {
	root := base
	if root == "" {
		root = "session"
	}
	existing := make(map[string]bool)
	for _, r := range windowTable(ctx, []string{"#{window_name}"}) {
		existing[r[0]] = true
	}
	cand := root
	for n := 2; existing[cand]; n++ {
		cand = root + "-" + strconv.Itoa(n)
	}
	return cand
}

func closeLauncherIfPresent(ctx *SelectContext) {
	for _, r := range windowTable(ctx, []string{"#{window_id}", "#{@launcher}"}) {
		if r[1] == "1" && validWindowID(r[0]) {
			ctx.Tmux.OK("kill-window", "-t", r[0])
		}
	}
}

func ensureLauncherBeforeEmpty(ctx *SelectContext, leaving string) {
	for _, r := range windowTable(ctx, []string{"#{window_index}", "#{window_id}"}) {
		if r[0] != leaving && r[1] != leaving {
			return
		}
	}
	args := []string{"new-window", "-t", "=" + ctx.Session + ":", "-n", "menu"}
	args = append(args, ctx.spawnEnvArgs()...)
	args = append(args, "-P", "-F", "#{window_id}", "--")
	args = append(args, ctx.selfCommand("--launcher")...)
	created, ok := ctx.Tmux.Out(args...)
	if !ok {
		return
	}
	wid := strings.TrimSpace(created)
	if validWindowID(wid) {
		ctx.Tmux.OK("set-option", "-w", "-t", wid, "@launcher", "1")
	}
}

func newWorkWindow(ctx *SelectContext, name string, argv []string, cwd string) string {
	args := []string{"new-window", "-t", "=" + ctx.Session + ":", "-n", name}
	if cwd != "" {
		args = append(args, "-c", cwd)
	}
	args = append(args, ctx.spawnEnvArgs()...)
	args = append(args, "-P", "-F", "#{window_index}", "--")
	args = append(args, argv...)
	created, ok := ctx.Tmux.Out(args...)
	if !ok {
		return ""
	}
	idx := strings.TrimSpace(created)
	if !validWindowIndex(idx) {
		return ""
	}
	return idx
}

// openNew opens a new Claude Code window running `--enter <dir> new`.
func openNew(ctx *SelectContext, dir string) bool {
	if !isDir(dir) || hasControlChars(dir) {
		return false
	}
	idx := newWorkWindow(ctx, uniqueWindowName(ctx, slugOf(dir)), ctx.selfCommand("--enter", dir, "new"), dir)
	if idx == "" {
		return false
	}
	ctx.Tmux.OK("set-option", "-w", "-t", "="+ctx.Session+":"+idx, "--", "@proj", dir)
	recordLaunchMode(ctx.StateDir, "claude-gw", dir, "")
	closeLauncherIfPresent(ctx)
	return true
}

// openResume opens a new Claude Code window resuming sid in dir.
func openResume(ctx *SelectContext, sid, dir string) bool {
	if !validSafeSID(sid) || !isDir(dir) || hasControlChars(dir) {
		return false
	}
	idx := newWorkWindow(ctx, uniqueWindowName(ctx, slugOf(dir)), ctx.selfCommand("--enter", dir, "resume", sid), dir)
	if idx == "" {
		return false
	}
	target := "=" + ctx.Session + ":" + idx
	ctx.Tmux.OK("set-option", "-w", "-t", target, "--", "@proj", dir)
	ctx.Tmux.OK("set-option", "-w", "-t", target, "--", "@sid", sid)
	recordLaunchMode(ctx.StateDir, "claude-gw", dir, sid)
	closeLauncherIfPresent(ctx)
	return true
}

// openTool switches to an already-open tool window or spawns a new one wrapped in toolScript.
func openTool(ctx *SelectContext, name string) bool {
	tools := readToolRegistry(ctx.ToolsFile, ctx.Home)
	var tool *ToolInfo
	for i := range tools {
		if !tools[i].IsWarning && tools[i].Name == name {
			tool = &tools[i]
			break
		}
	}
	if tool == nil {
		return false
	}
	for _, r := range windowTable(ctx, []string{"#{window_index}", "#{@tool}", "#{@proj}", "#{window_name}"}) {
		idx, tag, proj, wname := r[0], r[1], r[2], r[3]
		if tag == tool.Name || (tag == "" && proj == "" && wname == tool.Name) {
			return ctx.Tmux.OK("select-window", "-t", "="+ctx.Session+":"+idx)
		}
	}
	argv := []string{"/bin/sh", "-c", toolScript, "sh", ctx.ToolsRepo, tool.Name, tool.Dir, tool.Cmd, ui("banner.tool_failed")}
	idx := newWorkWindow(ctx, tool.Name, argv, "")
	if idx == "" {
		return false
	}
	ctx.Tmux.OK("set-option", "-w", "-t", "="+ctx.Session+":"+idx, "@tool", tool.Name)
	closeLauncherIfPresent(ctx)
	return true
}

// openDirect opens a work window running a direct-subscription CLI bypassing the gateway.
func openDirect(ctx *SelectContext, agent, dir, sid string) bool {
	if !isDirectAgent(agent) || !isDir(dir) || hasControlChars(dir) {
		return false
	}
	spec := directAgents[agent]
	if !isValidDirectSID(sid) {
		return false
	}
	concreteSID := ""
	if sid != "" && sid != continueLast && sid != resumePicker {
		concreteSID = sid
	}
	baseName := spec.WindowPrefix + "-" + slugOf(dir)
	if !spec.SupportsClaudeResume && concreteSID != "" {
		if resolved := directSessionTitle(agent, concreteSID, ctx.Home); resolved != "" {
			if lbl := windowLabel(resolved); lbl != "" {
				baseName = lbl
			}
		}
	}
	wname := uniqueWindowName(ctx, baseName)
	cmdArgs := []string{"--enter-direct", agent, dir}
	if sid != "" {
		cmdArgs = append(cmdArgs, sid)
	}
	idx := newWorkWindow(ctx, wname, ctx.selfCommand(cmdArgs...), dir)
	if idx == "" {
		return false
	}
	target := "=" + ctx.Session + ":" + idx
	ctx.Tmux.OK("set-option", "-w", "-t", target, "--", "@proj", dir)
	ctx.Tmux.OK("set-option", "-w", "-t", target, "--", "@tool", "direct-"+agent)
	if spec.SupportsClaudeResume {
		recordLaunchMode(ctx.StateDir, "claude-direct", dir, concreteSID)
		if concreteSID != "" {
			ctx.Tmux.OK("set-option", "-w", "-t", target, "--", "@sid", concreteSID)
		}
	} else {
		if concreteSID != "" {
			ctx.Tmux.OK("set-option", "-w", "-t", target, "--", "@direct_sid", concreteSID)
		}
		if want := windowLabel(wname); want != "" {
			a0, a1, i0, i1, _ := splitHalves(want)
			keys := [4]string{"@a0", "@a1", "@i0", "@i1"}
			vals := [4]string{a0, a1, i0, i1}
			for j := 0; j < 4; j++ {
				ctx.Tmux.OK("set-option", "-w", "-t", target, "--", keys[j], vals[j])
			}
		}
	}
	closeLauncherIfPresent(ctx)
	return true
}

// compactWindows renumbers all windows in the code session sequentially from base-index.
func compactWindows(ctx *SelectContext) bool {
	return ctx.Tmux.OK("move-window", "-r", "-t", "="+ctx.Session)
}

// killWindow closes a work window by index, refusing @launcher=1 and legacy menu windows.
func killWindow(ctx *SelectContext, target string) bool {
	if !validWindowIndex(target) {
		return false
	}
	info, ok := ctx.Tmux.Out("display-message", "-t", "="+ctx.Session+":"+target, "-p",
		"#{window_id}\t#{window_name}\t#{@proj}\t#{@launcher}")
	if !ok || strings.TrimSpace(info) == "" {
		return false
	}
	parts := padSplit(strings.TrimRight(info, "\n"), "\t", 4)
	wid, name, proj, launcher := parts[0], parts[1], parts[2], parts[3]
	if launcher == "1" || (name == "menu" && proj == "") || !validWindowID(wid) {
		return false
	}
	ensureLauncherBeforeEmpty(ctx, wid)
	return ctx.Tmux.OK("kill-window", "-t", wid)
}

// popupGeometry computes (width, height, x, y) for the floating menu pane.
func popupGeometry(ww, wh int) (w, h, x, y string) {
	if ww < narrowBreakpoint {
		return "100%", "100%", "0", "0"
	}
	maxw := ww - 4
	maxh := wh - 4
	if maxw < narrowBreakpoint {
		maxw = ww
	}
	if maxw > 200 {
		maxw = 200
	}
	if maxh < 20 {
		maxh = wh
	}
	px := (ww - maxw) / 2
	if px < 0 {
		px = 0
	}
	py := (wh - maxh) / 2
	if py < 0 {
		py = 0
	}
	return strconv.Itoa(maxw), strconv.Itoa(maxh), strconv.Itoa(px), strconv.Itoa(py)
}

func intOrDefault(s string, def int) int {
	if s == "" {
		return def
	}
	for i := 0; i < len(s); i++ {
		if s[i] < '0' || s[i] > '9' {
			return def
		}
	}
	v, err := strconv.Atoi(s)
	if err != nil {
		return def
	}
	return v
}

func popupCommand(ctx *SelectContext) []string {
	return ctx.selfCommand("--switch")
}

// openPopup toggles the floating menu pane for a client's session (new-pane -O with display-popup fallback).
func openPopup(ctx *SelectContext, client string) int {
	return openPopupWithExec(ctx, client, defaultExecFunc)
}

func parsePopupCtxEnv(raw string) (session, cw, ch, ww, wh, wid, launcher string, ok bool) {
	if raw == "" {
		return "", "", "", "", "", "", "", false
	}
	parts := strings.Split(raw, "|")
	if len(parts) != 7 {
		return "", "", "", "", "", "", "", false
	}
	session = strings.TrimSpace(parts[0])
	if session == "" || hasControlChars(session) {
		return "", "", "", "", "", "", "", false
	}
	return session, parts[1], parts[2], parts[3], parts[4], parts[5], parts[6], true
}

func openPopupWithExec(ctx *SelectContext, client string, execFn ExecFunc) int {
	if client != "" && !validClient(client) {
		return 1
	}

	var session, cw, ch, ww, wh, wid, launcher string
	haveCtx := false
	if client != "" && ctx.Env != nil {
		if s, cws, chs, wws, whs, wids, lch, ok := parsePopupCtxEnv(ctx.Env["CS_POPUP_CTX"]); ok {
			session, cw, ch, ww, wh, wid, launcher = s, cws, chs, wws, whs, wids, lch
			haveCtx = true
		}
	}

	if haveCtx {
		// Fast path: tmux.conf already passed client geometry via CS_POPUP_CTX.
		// If caller verified no @menu_pane=1 exists (CS_POPUP_NO_MENU=1), skip list-panes completely.
		if ctx.Env["CS_POPUP_NO_MENU"] != "1" {
			if ctx.closeMenuPanes(session) {
				return 0
			}
		}
		if launcher == "1" {
			return 0
		}
	} else {
		if client != "" {
			session = ctx.clientSession(client, "")
		}
		if session == "" {
			session = ctx.Session
		}
		if ctx.closeMenuPanes(session) {
			return 0
		}
		if client != "" {
			info, _ := ctx.Tmux.Out("display-message", "-t", client, "-p",
				"#{client_width}\t#{client_height}\t#{window_width}\t#{window_height}\t#{window_id}\t#{@launcher}")
			parts := padSplit(strings.TrimRight(info, "\n"), "\t", 6)
			cw, ch, ww, wh, wid, launcher = parts[0], parts[1], parts[2], parts[3], parts[4], parts[5]
		} else {
			listing, _ := ctx.Tmux.Out("list-clients", "-t", "="+ctx.Session, "-F",
				"#{client_name}\t#{client_width}\t#{client_height}\t#{window_width}\t#{window_height}\t#{window_id}\t#{@launcher}")
			lines := splitLines(listing)
			first := ""
			if len(lines) > 0 {
				first = lines[0]
			}
			parts := padSplit(first, "\t", 7)
			client, cw, ch, ww, wh, wid, launcher = parts[0], parts[1], parts[2], parts[3], parts[4], parts[5], parts[6]
		}
		if client == "" || !validClient(client) {
			return 1
		}
		if launcher == "1" {
			return 0
		}
	}

	cwi := intOrDefault(cw, 140)
	chi := intOrDefault(ch, 40)
	defH := chi
	if chi > 2 {
		defH = chi - 2
	}
	width, height, x, y := popupGeometry(intOrDefault(ww, cwi), intOrDefault(wh, defH))

	var envArgs []string
	hasSelf := false
	for _, key := range popupEnvKeys {
		val := ""
		if ctx.Env != nil {
			val = ctx.Env[key]
		}
		if val != "" && !hasControlChars(val) {
			envArgs = append(envArgs, "-e", key+"="+val)
			if key == "CLAUDE_SELECT_SELF" {
				hasSelf = true
			}
		}
	}
	if !hasSelf && len(ctx.SelfArgv) == 1 && ctx.SelfArgv[0] != "" && !hasControlChars(ctx.SelfArgv[0]) {
		envArgs = append(envArgs, "-e", "CLAUDE_SELECT_SELF="+ctx.SelfArgv[0])
	}
	envArgs = append(envArgs, "-e", "CLAUDE_SELECT_CLIENT="+client)

	command := popupCommand(ctx)
	target := "=" + ctx.Session + ":"
	if validWindowID(wid) {
		target = wid
	}

	newPaneArgs := []string{"new-pane", "-t", target, "-O", "-C", "-A", "-B", "none"}
	newPaneArgs = append(newPaneArgs, envArgs...)
	newPaneArgs = append(newPaneArgs, "-x", width, "-y", height, "-X", x, "-Y", y, "-P", "-F", "#{pane_id}", "--")
	newPaneArgs = append(newPaneArgs, command...)

	if haveCtx {
		// Atomic single-IPC spawn + tag: new-pane -A makes the floating pane active so set-option -p tags it.
		res := ctx.Tmux.runChained(newPaneArgs, []string{"set-option", "-p", "@menu_pane", "1"})
		if !res.TimedOut && res.ReturnCode == 0 && strings.TrimSpace(string(res.Stdout)) != "" {
			return 0
		}
	} else {
		paneOut, ok := ctx.Tmux.Out(newPaneArgs...)
		pane := strings.TrimSpace(paneOut)
		if ok && pane != "" {
			ctx.Tmux.OK("set-option", "-p", "-t", pane, "@menu_pane", "1")
			return 0
		}
	}

	ctx.Tmux.OK("display-popup", "-C", "-c", client)
	popupArgs := []string{"display-popup", "-c", client, "-E", "-B"}
	popupArgs = append(popupArgs, envArgs...)
	popupArgs = append(popupArgs, "-w", width, "-h", height, "--")
	popupArgs = append(popupArgs, command...)
	argv, err := ctx.Tmux.Argv(popupArgs...)
	if err != nil || len(argv) == 0 {
		return 1
	}
	if execFn != nil {
		_ = execFn(argv[0], argv, envMapToSlice(ctx.Env))
	}
	return 1
}

// runAction executes `--action <verb> [args...]` with legacy exit codes.
func runAction(ctx *SelectContext, args []string) int {
	client := ""
	pane := ""
	if ctx.Env != nil {
		client = ctx.Env["CLAUDE_SELECT_CLIENT"]
		pane = ctx.Env["TMUX_PANE"]
	}
	verb := ""
	if len(args) > 0 {
		verb = args[0]
	}
	first := ""
	if len(args) > 1 {
		first = args[1]
	}
	switch verb {
	case "win":
		if !validWindowIndex(first) || !ctx.Tmux.OK("select-window", "-t", "="+ctx.Session+":"+first) {
			return 1
		}
		return switchClientToCodeIfShell(ctx, client, pane)
	case "new":
		if openNew(ctx, first) {
			return switchClientToCodeIfShell(ctx, client, pane)
		}
		return 1
	case "resume":
		second := ""
		if len(args) > 2 {
			second = args[2]
		}
		if openResume(ctx, first, second) {
			return switchClientToCodeIfShell(ctx, client, pane)
		}
		return 1
	case "tool":
		if first != "" && openTool(ctx, first) {
			return switchClientToCodeIfShell(ctx, client, pane)
		}
		return 1
	case "direct":
		second := ctx.Home
		if len(args) > 2 {
			second = args[2]
		}
		third := ""
		if len(args) > 3 {
			third = args[3]
		}
		if openDirect(ctx, first, second, third) {
			return switchClientToCodeIfShell(ctx, client, pane)
		}
		return 1
	case "shell":
		return openShell(ctx, client)
	case "killwin":
		if killWindow(ctx, first) {
			return 0
		}
		return 1
	case "compact":
		if compactWindows(ctx) {
			return 0
		}
		return 1
	case "detach":
		if ctx.Tmux.OK("detach-client") {
			return 0
		}
		return 1
	default:
		return 2
	}
}

// publishRefreshSocket stores sockPath in the code session's @claude-select-fzf option.
func publishRefreshSocket(ctx *SelectContext, sockPath string) bool {
	return ctx.Tmux.OK("set-option", "-t", "="+ctx.Session+":", "--", fzfSocketOption, sockPath)
}

// unpublishRefreshSocket removes the code session's @claude-select-fzf option.
func unpublishRefreshSocket(ctx *SelectContext) bool {
	return ctx.Tmux.OK("set-option", "-ut", "="+ctx.Session+":", fzfSocketOption)
}
