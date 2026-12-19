// Full CLI commands for claude-select: web client registration, tmux entry,
// shell session lifecycle, ANSI/TSV data producers, and interactive terminal prompts.
package main

import (
	"bufio"
	"bytes"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unsafe"
)

const (
	ansiDim   = "\x1b[2m"
	ansiReset = "\x1b[0m"
	ansiBell  = "\x1b[1;91m"
	ansiWarn  = "\x1b[33m"
)

var (
	webRoleOptions = map[string]string{
		"web-main":  "@cs_web_main",
		"web-split": "@cs_web_split",
	}

	defaultAnchorLabels = []string{
		"org.macos-platform.tmux",
		"org.macos-platform.workspace",
		"com.local.workspace-tmux",
		"com.local.workspace",
		"com.local.macosconfigs-tmux",
	}

	anchorLabelRe     = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`)
	posIntRe          = regexp.MustCompile(`^[1-9][0-9]*$`)
	nonNegIntRe       = regexp.MustCompile(`^[0-9]+$`)
	launchctlListPID  = regexp.MustCompile(`(?m)^\s*"PID"\s*=\s*([1-9][0-9]*)\s*;`)
	launchctlPrintPID = regexp.MustCompile(`(?m)^\s*pid\s*=\s*([1-9][0-9]*)\s*$`)

	anchorWaitTicks    = 40
	anchorWaitInterval = 250 * time.Millisecond
	anchorWarnSleep    = 3 * time.Second
	launchctlBin       = "/bin/launchctl"
	launchctlRunFunc   = func(argv []string) ProcResult {
		return runExecWithTimeout(argv, 5*time.Second)
	}
	fdIsTTYFn = isFDTTY
	ttyNameFn = ttyName
)

type webClientEnv struct {
	role, url, keyPath, nativeSelection string
}

// takeWebClientEnv pops the four WebUI client identity variables from env so tmux never inherits them.
func takeWebClientEnv(env map[string]string) webClientEnv {
	if env == nil {
		return webClientEnv{}
	}
	w := webClientEnv{
		role:            env["CLAUDE_SELECT_CLIENT_ROLE"],
		url:             env["CLAUDE_SELECT_WEB_URL"],
		keyPath:         env["CLAUDE_SELECT_WEB_KEY"],
		nativeSelection: env["CLAUDE_SELECT_NATIVE_SELECTION"],
	}
	delete(env, "CLAUDE_SELECT_CLIENT_ROLE")
	delete(env, "CLAUDE_SELECT_WEB_URL")
	delete(env, "CLAUDE_SELECT_WEB_KEY")
	delete(env, "CLAUDE_SELECT_NATIVE_SELECTION")
	return w
}

func isFDTTY(fd int) bool {
	_, err := ioctlGetTermios(fd)
	return err == nil
}

// ttyName returns the /dev/... TTY device path for fd on macOS, or "" when fd is not a TTY.
func ttyName(fd int) string {
	if !isFDTTY(fd) {
		return ""
	}
	const darwinPathMax = 1024
	var buf [darwinPathMax]byte
	_, _, errno := syscall.Syscall(
		syscall.SYS_FCNTL,
		uintptr(fd),
		uintptr(syscall.F_GETPATH),
		uintptr(unsafe.Pointer(&buf[0])),
	)
	if errno != 0 {
		return ""
	}
	n := bytes.IndexByte(buf[:], 0)
	if n < 0 {
		n = len(buf)
	}
	path := string(buf[:n])
	if !strings.HasPrefix(path, "/dev/") {
		return ""
	}
	return path
}

// noteWebClient records the terminal's "tty pid" under its WebUI role server option before exec into tmux.
func noteWebClient(ctx *SelectContext, web webClientEnv, tty string, pid int) bool {
	option, ok := webRoleOptions[web.role]
	if !ok {
		return false
	}
	me := tty
	if me == "" {
		me = ttyNameFn(0)
	}
	if !strings.HasPrefix(me, "/dev/") || hasControlChars(me) {
		return false
	}
	if pid <= 0 {
		pid = os.Getpid()
	}
	if !ctx.Tmux.OK("set-option", "-s", "--", option, fmt.Sprintf("%s %d", me, pid)) {
		return false
	}
	if web.url != "" && web.keyPath != "" && !hasControlChars(web.url+web.keyPath) {
		ctx.Tmux.OK("set-option", "-s", "--", "@cs_web_url", web.url)
		ctx.Tmux.OK("set-option", "-s", "--", "@cs_web_key", web.keyPath)
	}
	return true
}

// sourceNativeSelection loads tmux-native-selection.conf for a web-split client that declared support.
func sourceNativeSelection(ctx *SelectContext, web webClientEnv) bool {
	if web.role != "web-split" || web.nativeSelection != "1" {
		return true
	}
	fragment := filepath.Join(resolveAssetsDir(ctx.Env, ctx.Home), "tmux-native-selection.conf")
	f, err := os.Open(fragment)
	if err != nil {
		return false
	}
	info, statErr := f.Stat()
	_ = f.Close()
	if statErr != nil || info.IsDir() {
		return false
	}
	return ctx.Tmux.OK("source-file", fragment)
}

func rsplit2(s string, sep byte) (string, string, string, bool) {
	i2 := strings.LastIndexByte(s, sep)
	if i2 < 0 {
		return "", "", "", false
	}
	i1 := strings.LastIndexByte(s[:i2], sep)
	if i1 < 0 {
		return "", "", "", false
	}
	return s[:i1], s[i1+1 : i2], s[i2+1:], true
}

// tmuxContextIsLive verifies TMUX/TMUX_PANE against the live tmux server and drops them when stale.
func tmuxContextIsLive(ctx *SelectContext, env map[string]string, tty string) bool {
	if env == nil {
		return false
	}
	tmuxVal := env["TMUX"]
	pane := env["TMUX_PANE"]
	socketPath, pidPart, sessPart, hasThree := rsplit2(tmuxVal, ',')
	if hasThree &&
		socketPath != "" &&
		filepath.IsAbs(socketPath) &&
		!hasControlChars(socketPath) &&
		posIntRe.MatchString(pidPart) &&
		nonNegIntRe.MatchString(sessPart) &&
		tty != "" &&
		filepath.IsAbs(tty) &&
		validPaneID(pane) {
		probe, err := NewSelectTmux(ctx.Tmux.TmuxBin, "", socketPath, ctx.Tmux.Runner)
		if err == nil {
			res := probe.Run("display-message", "-p", "-t", pane, "--", "#{socket_path}\t#{pane_id}\t#{pid}\t#{pane_tty}")
			if !res.TimedOut && res.ReturnCode == 0 {
				raw := strings.TrimRight(string(res.Stdout), "\n")
				fields := strings.Split(raw, "\t")
				if len(fields) == 4 &&
					fields[0] == socketPath &&
					fields[1] == pane &&
					fields[2] == pidPart &&
					fields[3] == tty {
					return true
				}
			}
		}
	}
	delete(env, "TMUX")
	delete(env, "TMUX_PANE")
	return false
}

func launchdRunningPID(label string) int {
	res := launchctlRunFunc([]string{launchctlBin, "list", label})
	if res.TimedOut || res.ReturnCode != 0 {
		return 0
	}
	text := string(res.Stdout)
	if m := launchctlListPID.FindStringSubmatch(text); len(m) == 2 {
		if pid, err := strconv.Atoi(m[1]); err == nil && pid > 0 {
			return pid
		}
	}
	if m := launchctlPrintPID.FindStringSubmatch(text); len(m) == 2 {
		if pid, err := strconv.Atoi(m[1]); err == nil && pid > 0 {
			return pid
		}
	}
	return 0
}

// ensureTmuxAnchor starts the default tmux server via its LaunchAgent anchor when not yet running.
func ensureTmuxAnchor(ctx *SelectContext, env map[string]string) string {
	if env == nil {
		env = ctx.Env
	}
	if env == nil {
		env = envMapFromEnviron()
	}
	rawLabels, explicit := env["MPCLAUDE_ANCHOR_LABELS"]
	if !explicit && (ctx.Tmux.SocketPath != "" || ctx.Tmux.SocketName != defaultSocket) {
		return ""
	}
	var labels []string
	if explicit {
		for _, part := range strings.Split(rawLabels, ",") {
			if trimmed := strings.TrimSpace(part); trimmed != "" {
				labels = append(labels, trimmed)
			}
		}
	} else {
		labels = defaultAnchorLabels
	}
	if len(labels) == 0 {
		return ""
	}
	if ctx.Tmux.OK("display-message", "-p", "#{pid}") {
		return ""
	}
	label := labels[0]
	if strings.Contains(label, "..") || !anchorLabelRe.MatchString(label) {
		return ""
	}
	domain := fmt.Sprintf("gui/%d/%s", os.Getuid(), label)
	if launchdRunningPID(label) > 0 {
		_ = launchctlRunFunc([]string{launchctlBin, "kill", "SIGHUP", domain})
	} else {
		_ = launchctlRunFunc([]string{launchctlBin, "kickstart", domain})
	}
	for i := 0; i < anchorWaitTicks; i++ {
		if ctx.Tmux.OK("display-message", "-p", "#{pid}") {
			return ""
		}
		time.Sleep(anchorWaitInterval)
	}
	return ui("cli.anchor_not_started", "label", label)
}

func clientFeatureArgs(env map[string]string) []string {
	if env == nil {
		return nil
	}
	if features := env["TMUX_CLIENT_FEATURES"]; features != "" {
		return []string{"-T", features}
	}
	return nil
}

// cmdShell attaches to the standalone shell session, ensuring the anchor, session, and WebUI options first.
func cmdShell(ctx *SelectContext, web webClientEnv, execFn ExecFunc) int {
	if ctx.Tmux.SocketPath == "" && ctx.Tmux.SocketName == defaultSocket && !ctx.Tmux.OK("display-message", "-p", "#{pid}") {
		_ = ensureTmuxAnchor(ctx, ctx.Env)
	}
	if !ensureShellSession(ctx) {
		return 1
	}
	noteWebClient(ctx, web, "", 0)
	sourceNativeSelection(ctx, web)
	args := append(clientFeatureArgs(ctx.Env), "attach-session", "-t", "="+ctx.ShellSession)
	argv, err := ctx.Tmux.Argv(args...)
	if err != nil || len(argv) == 0 {
		return 1
	}
	if execFn == nil {
		execFn = defaultExecFunc
	}
	_ = execFn(argv[0], argv, envMapToSlice(ctx.Env))
	return 1
}

// cmdShellExited returns non-web-split clients on the last shell pane back to the code session.
func cmdShellExited(ctx *SelectContext) int {
	targetCtx := ctx
	tmuxVal := ""
	if ctx.Env != nil {
		tmuxVal = ctx.Env["TMUX"]
	} else {
		tmuxVal = os.Getenv("TMUX")
	}
	if socketPath, _, _ := strings.Cut(tmuxVal, ","); socketPath != "" {
		tm, err := NewSelectTmux(ctx.Tmux.TmuxBin, "", socketPath, ctx.Tmux.Runner)
		if err != nil {
			return 0
		}
		cloned := *ctx
		cloned.Tmux = tm
		targetCtx = &cloned
	}

	panesOut, _ := targetCtx.Tmux.Out("list-panes", "-s", "-t", "="+targetCtx.ShellSession, "-F", "x")
	if len(splitLines(panesOut)) != 1 {
		return 0
	}
	fmtStr := "#{client_name}" + unitSep + "#{client_last_session}"
	listing, _ := targetCtx.Tmux.Out("list-clients", "-t", "="+targetCtx.ShellSession, "-F", fmtStr)
	for _, line := range splitLines(listing) {
		name, last, _ := strings.Cut(line, unitSep)
		if name == "" || last != targetCtx.Session || !validClient(name) {
			continue
		}
		if clientWebRole(targetCtx, name) == "web-split" {
			continue
		}
		targetCtx.Tmux.OK("switch-client", "-c", name, "-t", "="+targetCtx.Session)
	}
	return 0
}

// cmdEnterTmux starts or attaches the code session with the launcher window.
func cmdEnterTmux(ctx *SelectContext, web webClientEnv, execFn ExecFunc) int {
	if !filepath.IsAbs(ctx.Tmux.TmuxBin) || !isExecutableFile(ctx.Tmux.TmuxBin) {
		fmt.Fprintln(os.Stderr, ui("cli.no_tmux"))
		return 1
	}
	if warning := ensureTmuxAnchor(ctx, ctx.Env); warning != "" {
		fmt.Fprintf(os.Stderr, "\x1b[1;93m⚠ %s\x1b[0m\n", warning)
		time.Sleep(anchorWarnSleep)
	}
	noteWebClient(ctx, web, "", 0)

	args := clientFeatureArgs(ctx.Env)
	if ctx.TmuxConf != "" {
		args = append(args, "-f", ctx.TmuxConf)
	}
	args = append(args, "new-session", "-A", "-D", "-s", ctx.Session, "-n", "menu", "--")
	args = append(args, ctx.selfCommand("--launcher")...)
	argv, err := ctx.Tmux.Argv(args...)
	if err != nil || len(argv) == 0 {
		return 1
	}
	if execFn == nil {
		execFn = defaultExecFunc
	}
	_ = execFn(argv[0], argv, envMapToSlice(ctx.Env))
	return 1
}

func dropStaleTmuxEnv(ctx *SelectContext, env map[string]string) {
	if env == nil || env["TMUX"] == "" {
		return
	}
	if !fdIsTTYFn(0) && !fdIsTTYFn(1) {
		return
	}
	tty := ttyNameFn(0)
	if tty == "" {
		delete(env, "TMUX")
		delete(env, "TMUX_PANE")
		return
	}
	tmuxContextIsLive(ctx, env, tty)
}

// cmdDefault enters tmux from outside, or toggles the popup / selects menu from inside live tmux.
func cmdDefault(ctx *SelectContext, web webClientEnv, execFn ExecFunc) int {
	if ctx.Env == nil {
		ctx.Env = envMapFromEnviron()
	}
	dropStaleTmuxEnv(ctx, ctx.Env)
	if ctx.Env["TMUX"] == "" {
		return cmdEnterTmux(ctx, web, execFn)
	}
	if openPopupWithExec(ctx, "", execFn) == 0 {
		return 0
	}
	if ctx.Tmux.OK("select-window", "-t", "="+ctx.Session+":menu") {
		return 0
	}
	fmt.Fprintln(os.Stdout, ui("cli.default_hint"))
	return 0
}

func pyBasename(path string) string {
	if path == "" {
		return ""
	}
	idx := strings.LastIndexByte(path, '/')
	if idx < 0 {
		return path
	}
	return path[idx+1:]
}

func formatMenuRow(action, key, display string) string {
	return action + "\t" + key + "\t" + display
}

func renderRunningRows(windows [][]string) []string {
	rows := []string{formatMenuRow("HEAD", "", ansiDim+ui("menu.running_head")+ansiReset)}
	for _, entry := range windows {
		r := make([]string, 6)
		copy(r, entry)
		index, name, proj, bell, launcher, tool := r[0], r[1], r[2], r[3], r[4], r[5]
		if launcher == "1" || (name == "menu" && proj == "" && tool == "") {
			continue
		}
		mode := windowClientMode(tool, proj, "")
		tag := clientModeLabel(mode)
		var mark string
		switch {
		case bell == "1":
			mark = ansiBell + "\U0001f514" + ansiReset
		case strings.HasPrefix(tool, "direct-"):
			mark = "⚡"
		case tool != "":
			mark = "◇"
		default:
			mark = "●"
		}
		base := pyBasename(proj)
		var detail string
		switch {
		case base != "" && tag != "":
			detail = base + " · [" + tag + "]"
		case tag != "":
			detail = "[" + tag + "]"
		default:
			detail = base
		}
		rows = append(rows, formatMenuRow("WIN", index, fmt.Sprintf("%s %s  %s  %s%s%s", mark, index, name, ansiDim, detail, ansiReset)))
	}
	if len(rows) == 1 {
		rows = append(rows, formatMenuRow("HEAD", "", ansiDim+ui("menu.running_empty")+ansiReset))
	}
	return rows
}

func renderStaticRows(tools []ToolInfo, projects []ProjectInfo, toolsFile string) []string {
	rows := []string{
		formatMenuRow("HEAD", "", " "),
		formatMenuRow("HEAD", "", ansiDim+ui("menu.tools_head")+ansiReset),
		formatMenuRow("SHELL", "", ui("menu.shell_row")+"  "+ansiDim+ui("menu.shell_hint")+ansiReset),
	}
	type directKey struct {
		agent string
		sid   string
	}
	existingDirect := make(map[directKey]bool)
	for _, tool := range tools {
		switch {
		case tool.IsWarning:
			rows = append(rows, formatMenuRow("HEAD", "", ansiWarn+ui("menu.tools_warning", "reason", tool.Label)+ansiReset))
		case tool.DirectAgent != "":
			existingDirect[directKey{agent: tool.DirectAgent, sid: tool.DirectSID}] = true
			dkey := tool.DirectAgent
			if tool.DirectSID != "" {
				dkey += unitSep + tool.DirectSID
			}
			rows = append(rows, formatMenuRow("DIRECT", dkey, "⚡ "+tool.Label))
		default:
			rows = append(rows, formatMenuRow("TOOL", tool.Name, "◇ "+tool.Label))
		}
	}
	if len(tools) == 0 {
		rows = append(rows, formatMenuRow("HEAD", "", ansiDim+ui("menu.tools_empty", "path", toolsFile)+ansiReset))
	}
	for _, entry := range directToolEntries() {
		if !existingDirect[directKey{agent: entry.DirectAgent, sid: entry.DirectSID}] {
			dkey := entry.DirectAgent
			if entry.DirectSID != "" {
				dkey += unitSep + entry.DirectSID
			}
			rows = append(rows, formatMenuRow("DIRECT", dkey, "⚡ "+entry.Label))
		}
	}

	rows = append(rows,
		formatMenuRow("HEAD", "", " "),
		formatMenuRow("HEAD", "", ansiDim+ui("menu.recent_head")+ansiReset),
	)
	for _, project := range projects {
		var badges []string
		for _, m := range project.Clients {
			if lbl := clientModeLabel(m); lbl != "" {
				badges = append(badges, "["+lbl+"]")
			}
		}
		tagStr := ""
		if len(badges) > 0 {
			tagStr = "  " + strings.Join(badges, " ")
		}
		rows = append(rows, formatMenuRow("RHERE", project.CWD,
			fmt.Sprintf("★ %s%s  %s%s%s", pyBasename(project.CWD), tagStr, ansiDim, project.Meta, ansiReset)))
	}
	if len(projects) == 0 {
		rows = append(rows, formatMenuRow("HEAD", "", ansiDim+ui("menu.recent_empty")+ansiReset))
	}
	return rows
}

func renderDirRows(bdir, home string) []string {
	if bdir == "" {
		bdir = home
	}
	target, entries, _ := scanDirectories(bdir, home, nil, 4)
	rows := []string{
		formatMenuRow("HEAD", "", " "),
		formatMenuRow("HEAD", "", ansiDim+ui("menu.dirs_head", "dir", target)+ansiReset),
		formatMenuRow("MKDIR", target, ui("menu.mkdir_row")),
		formatMenuRow("NEW", target, ui("menu.new_here")),
		formatMenuRow("RHERE", target, ui("menu.resume_here")),
	}
	for _, entry := range entries {
		if entry.IsParent {
			rows = append(rows, formatMenuRow("DIR", entry.Path, ui("row.parent_dir")))
		} else {
			rows = append(rows, formatMenuRow("DIR", entry.Path, "\U0001f4c1 "+entry.Name+"/"))
		}
	}
	return rows
}

func renderSessionRows(directory string, sessions []SessionInfo) []string {
	rows := []string{
		formatMenuRow("HEAD", "", ansiDim+ui("menu.sessions_head", "name", pyBasename(directory))+ansiReset),
		formatMenuRow("NEW", directory, ui("menu.new_here")),
		formatMenuRow("BACK", "", ui("menu.sessions_back")),
	}
	for _, item := range sessions {
		tag := clientModeLabel(item.Mode)
		switch item.Action {
		case "WIN":
			mark := "●"
			if item.Mode == "claude-direct" || item.Mode == "codex" || item.Mode == "agy" {
				mark = "⚡"
			}
			detail := item.Meta
			if tag != "" {
				detail = "[" + tag + "] · " + item.Meta
			}
			rows = append(rows, formatMenuRow("WIN", item.WinIndex,
				fmt.Sprintf("%s %s  %s%s%s", mark, item.Title, ansiDim, detail, ansiReset)))
		case "DIRECT":
			label := tag
			if label == "" {
				label = strings.ToUpper(item.Provider)
			}
			rows = append(rows, formatMenuRow("DIRECT", item.Provider+unitSep+item.SID,
				fmt.Sprintf("⚡ [%s] %s  %s%s%s", label, item.Title, ansiDim, item.Meta, ansiReset)))
		default:
			prefix := ""
			if item.Mode == "claude-direct" && tag != "" {
				prefix = "⚡ [" + tag + "] "
			} else if tag != "" {
				prefix = "[" + tag + "] "
			}
			rows = append(rows, formatMenuRow("RESUMEID", item.SID+unitSep+item.Dir,
				fmt.Sprintf("%s%s  %s%s%s", prefix, item.Title, ansiDim, item.Meta, ansiReset)))
		}
	}
	if len(sessions) == 0 {
		rows = append(rows, formatMenuRow("HEAD", "", ansiDim+ui("menu.sessions_empty")+ansiReset))
	}
	return rows
}

func emitLines(w io.Writer, lines []string) {
	var b strings.Builder
	for _, line := range lines {
		b.WriteString(line)
		b.WriteByte('\n')
	}
	_, _ = io.WriteString(w, b.String())
}

func cmdListTo(ctx *SelectContext, dir string, w io.Writer) int {
	winRows := windowTable(ctx, []string{
		"#{window_index}",
		"#{window_name}",
		"#{@proj}",
		"#{window_bell_flag}",
		"#{@launcher}",
		"#{@tool}",
	})
	tools := readToolRegistry(ctx.ToolsFile, ctx.Home)
	projects := listProjects(ctx.ClaudeDir, excludedProjectCWDs(ctx.Env, ctx.Home), true, ctx.Home, ctx.StateDir, 0)
	bdir := dir
	if bdir == "" {
		bdir = ctx.Home
	}
	var all []string
	all = append(all, renderRunningRows(winRows)...)
	all = append(all, renderStaticRows(tools, projects, ctx.ToolsFile)...)
	all = append(all, renderDirRows(bdir, ctx.Home)...)
	emitLines(w, all)
	return 0
}

// cmdList writes ANSI/TSV running, tools, recent projects, and directory rows to stdout.
func cmdList(ctx *SelectContext, dir string) int {
	return cmdListTo(ctx, dir, os.Stdout)
}

func cmdSessionsTo(ctx *SelectContext, dir string, w io.Writer) int {
	resolver := newTitleResolver(ctx.ClaudeDir)
	sessions := listSessions(resolver, dir, openSessionWindowModes(ctx), true, ctx.Home, ctx.StateDir, 0)
	emitLines(w, renderSessionRows(dir, sessions))
	return 0
}

// cmdSessions writes ANSI/TSV session rows for dir to stdout.
func cmdSessions(ctx *SelectContext, dir string) int {
	return cmdSessionsTo(ctx, dir, os.Stdout)
}

func cmdDataTo(ctx *SelectContext, kind string, w io.Writer) int {
	switch kind {
	case "recent":
		projects := listProjects(ctx.ClaudeDir, excludedProjectCWDs(ctx.Env, ctx.Home), true, ctx.Home, ctx.StateDir, 0)
		lines := make([]string, 0, len(projects))
		for _, p := range projects {
			lines = append(lines, fmt.Sprintf("%s\t%s\t%s", p.CWD, p.Meta, p.NewestSID))
		}
		emitLines(w, lines)
		return 0
	case "tools":
		tools := readToolRegistry(ctx.ToolsFile, ctx.Home)
		lines := make([]string, 0, len(tools))
		for _, t := range tools {
			if t.IsWarning {
				lines = append(lines, "!\t"+t.Label)
			} else {
				lines = append(lines, fmt.Sprintf("%s\t%s\t%s\t%s", t.Name, t.Label, t.Dir, t.Cmd))
			}
		}
		emitLines(w, lines)
		return 0
	case "running":
		text, ok := ctx.Tmux.Out("list-windows", "-t", "="+ctx.Session+":", "-F", strings.Join(windowFields, "\t"))
		if !ok {
			return 1
		}
		_, _ = io.WriteString(w, text)
		return 0
	default:
		return 2
	}
}

// cmdData writes machine-readable TSV output for recent, tools, or running.
func cmdData(ctx *SelectContext, kind string) int {
	return cmdDataTo(ctx, kind, os.Stdout)
}

func readPromptLine(r io.Reader) (string, bool) {
	line, err := bufio.NewReader(r).ReadString('\n')
	if err != nil && line == "" {
		return "", false
	}
	return strings.TrimRight(line, "\r\n"), true
}

func isPromptYes(s string) bool {
	switch s {
	case "y", "Y", "yes", "YES":
		return true
	default:
		return false
	}
}

func promptMkdirWith(dir string, in io.Reader, out io.Writer, sleep func(time.Duration)) int {
	if !isDir(dir) {
		fmt.Fprintln(out, ui("prompt.dir_missing", "path", dir))
		sleep(1200 * time.Millisecond)
		return 0
	}
	fmt.Fprint(out, ui("prompt.mkdir", "path", dir))
	line, ok := readPromptLine(in)
	if !ok {
		return 0
	}
	name := pyBasename(strings.TrimSpace(line))
	if name == "" || name == "." || name == ".." || validateDirname(name) != "" {
		fmt.Fprintln(out, ui("prompt.cancelled"))
		sleep(800 * time.Millisecond)
		return 0
	}
	target := filepath.Join(dir, name)
	if err := os.Mkdir(target, 0o755); err == nil {
		fmt.Fprintln(out, ui("prompt.created", "path", target))
	} else {
		fmt.Fprintln(out, ui("prompt.create_failed"))
	}
	sleep(800 * time.Millisecond)
	return 0
}

// cmdMkdirPrompt interactively creates one directory level under dir.
func cmdMkdirPrompt(dir string) int {
	return promptMkdirWith(dir, os.Stdin, os.Stdout, time.Sleep)
}

func promptXrmWith(ctx *SelectContext, action, key string, in io.Reader, out io.Writer, sleep func(time.Duration)) int {
	switch action {
	case "WIN":
		name := ""
		if validWindowIndex(key) {
			if text, ok := ctx.Tmux.Out("display-message", "-t", "="+ctx.Session+":"+key, "-p", "#{window_name}"); ok {
				name = strings.TrimSpace(text)
			}
		}
		if name == "" {
			fmt.Fprintln(out, ui("prompt.window_gone"))
			sleep(700 * time.Millisecond)
			return 0
		}
		fmt.Fprint(out, ui("prompt.close", "index", key, "name", name))
		line, ok := readPromptLine(in)
		if !ok {
			return 0
		}
		if isPromptYes(strings.TrimSpace(line)) {
			if killWindow(ctx, key) {
				fmt.Fprintln(out, ui("prompt.closed", "name", name))
			} else {
				fmt.Fprintln(out, ui("prompt.close_failed"))
			}
		} else {
			fmt.Fprintln(out, ui("prompt.cancelled"))
		}
		sleep(700 * time.Millisecond)
	case "DIR":
		if key == "" || !isDir(key) {
			fmt.Fprintln(out, ui("prompt.dir_missing", "path", key))
			sleep(1000 * time.Millisecond)
			return 0
		}
		fmt.Fprint(out, ui("prompt.rmdir", "path", key))
		line, ok := readPromptLine(in)
		if !ok {
			return 0
		}
		if isPromptYes(strings.TrimSpace(line)) {
			if err := syscall.Rmdir(key); err == nil {
				fmt.Fprintln(out, ui("prompt.removed", "path", key))
			} else {
				fmt.Fprintln(out, ui("prompt.remove_failed"))
			}
		} else {
			fmt.Fprintln(out, ui("prompt.cancelled"))
		}
		sleep(900 * time.Millisecond)
	}
	return 0
}

// cmdXrmPrompt interactively confirms closing a window or removing an empty directory.
func cmdXrmPrompt(ctx *SelectContext, action, key string) int {
	return promptXrmWith(ctx, action, key, os.Stdin, os.Stdout, time.Sleep)
}
