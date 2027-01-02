// Core data structures, validators, runtime context, and shared UI state for claude-select.
package main

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

const (
	unitSep           = "\x1f"
	socketPathEnv     = "CLAUDE_SELECT_SOCKET_PATH"
	defaultSocket     = "claude"
	codeSession       = "code"
	shellSession      = "shell"
	continueLast      = "@last"
	resumePicker      = "@pick"
	fzfSocketOption   = "@claude-select-fzf"
	narrowBreakpoint  = 96
	refreshDebounce   = 80 * time.Millisecond
	doubleClickWindow = 500 * time.Millisecond
	tmuxTimeout       = 8 * time.Second
	sqliteTimeout     = 2 * time.Second
	hotReloadExitCode = 75
)

var (
	clientRe      = regexp.MustCompile(`^(?:/[A-Za-z0-9._/-]+|[A-Za-z0-9][A-Za-z0-9._/-]*)$`)
	windowIndexRe = regexp.MustCompile(`^(?:0|[1-9][0-9]*)$`)
	windowIDRe    = regexp.MustCompile(`^@[0-9]+$`)
	paneIDRe      = regexp.MustCompile(`^%[0-9]+$`)
	socketNameRe  = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`)
	safeSIDRe     = regexp.MustCompile(`^[0-9A-Za-z][0-9A-Za-z._-]{0,127}$`)
	toolNameRe    = regexp.MustCompile(`^[A-Za-z0-9_.-]+$`)

	clientModeOrder = []string{"claude-gw", "claude-direct", "codex", "agy"}
	tabOrder        = []string{"running", "recent", "dirs", "tools"}
)

type DirectAgentSpec struct {
	ID                   string
	Binary               string
	WindowPrefix         string
	SupportsClaudeResume bool
}

var directAgents = map[string]DirectAgentSpec{
	"claude": {ID: "claude", Binary: "claude", WindowPrefix: "direct", SupportsClaudeResume: true},
	"codex":  {ID: "codex", Binary: "codex", WindowPrefix: "codex", SupportsClaudeResume: false},
	"agy":    {ID: "agy", Binary: "agy", WindowPrefix: "agy", SupportsClaudeResume: false},
}

type OpenWindowTag struct {
	Index string
	Mode  string
}

type WindowInfo struct {
	Index  string
	Name   string
	Proj   string
	SID    string
	Bell   bool
	Active bool
	Title  string
	Tool   string
}

func (w WindowInfo) clientMode() string {
	return windowClientMode(w.Tool, w.Proj, w.SID)
}

type ProjectInfo struct {
	CWD         string
	Meta        string
	NewestSID   string
	OpenWin     string
	Clients     []string
	OpenWindows []OpenWindowTag
}

type ToolInfo struct {
	Name        string
	Label       string
	Dir         string
	Cmd         string
	IsWarning   bool
	OpenWin     string
	DirectAgent string
	DirectSID   string
}

type SessionInfo struct {
	Action   string
	SID      string
	Dir      string
	WinIndex string
	Title    string
	Meta     string
	IsOpen   bool
	Provider string
	Mode     string
}

type DirectSessionInfo struct {
	Agent      string
	SID        string
	Title      string
	CWD        string
	UpdatedAt  float64
	Meta       string
	IsCWDMatch bool
}

type DirEntryInfo struct {
	Path        string
	Name        string
	IsParent    bool
	Depth       int
	Expanded    bool
	HasChildren bool
}

type Snapshot struct {
	Windows     []WindowInfo
	Projects    []ProjectInfo
	Tools       []ToolInfo
	Sessions    []SessionInfo
	SessionsDir string
	HasSessions bool
}

type ProcResult struct {
	Argv       []string
	ReturnCode int
	Stdout     []byte
	Stderr     []byte
	TimedOut   bool
}

type RunnerFunc func(argv []string) ProcResult

type SelectTmux struct {
	TmuxBin    string
	SocketName string
	SocketPath string
	Runner     RunnerFunc
	Timeout    time.Duration
}

type SelectContext struct {
	Tmux         *SelectTmux
	SelfArgv     []string
	ClaudeDir    string
	ToolsFile    string
	ToolsRepo    string
	TmuxConf     string
	Home         string
	StateDir     string
	Session      string
	ShellSession string
	Env          map[string]string
}

// Styled text span for rendering rows and modals without markup parsing.
type TextSpan struct {
	Text   string
	FG     string // hex "#rrggbb" or ""
	BG     string // hex "#rrggbb" or ""
	Bold   bool
	Italic bool
	Dim    bool
}

type ListRow struct {
	Kind       string // WIN, TOOL, WARN, PROJECT, DIR, SESSION, DIRECT_SESS, EMPTY
	Key        string
	Selectable bool
	Bell       bool
	ActiveWin  bool
	Main       []TextSpan
	Aux        []TextSpan
	Win        *WindowInfo
	Tool       *ToolInfo
	Project    *ProjectInfo
	Dir        *DirEntryInfo
	Session    *SessionInfo
	DirectSess *DirectSessionInfo
}

type ListViewState struct {
	Rows           []ListRow
	Index          int
	Scroll         int
	LastClickIndex int
	LastClickTime  time.Time
}

type ModalKind int

const (
	ModalNone ModalKind = iota
	ModalConfirm
	ModalMkdir
	ModalDirect
)

type ConfirmModalState struct {
	Title        string
	Target       string
	Detail       string
	ConfirmLabel string
	FocusIdx     int // 0=Cancel (default), 1=Confirm
	ActionKind   string
	WindowIndex  string
	WindowTitle  string
	DirPath      string
	DirName      string
}

type MkdirModalState struct {
	ParentDir string
	Input     string
	Cursor    int // rune index
	Error     string
	FocusIdx  int // 0=Input, 1=Cancel, 2=Create
}

type DirectModalState struct {
	TargetDir string
	ResumeSID string
	List      ListViewState
	// FocusIdx: 0..4 choices, 5=history list (if len(List.Rows)>0), 6=Cancel
	FocusIdx int
}

type ToastState struct {
	Text      string
	Severity  string // "info", "warn", "error"
	ExpiresAt time.Time
}

type AppState struct {
	Mode         string // "once" or "loop"
	DirFile      string
	BrowseDir    string
	ExpandedDirs map[string]bool

	Windows    []WindowInfo
	Projects   []ProjectInfo
	Tools      []ToolInfo
	DirEntries []DirEntryInfo
	DirErr     string

	SessionsDir     string
	SessionsOpen    bool
	SessionsLoading bool
	Sessions        []SessionInfo
	SessionsReturn  string

	ActiveTab    string
	LastSection  string
	FocusedArea  string // "running", "tools", "recent", "dirs", "sessions", "filter"
	IsNarrow     bool
	FilterQuery  string
	FilterCursor int // rune index

	Lists map[string]*ListViewState

	Modal   ModalKind
	Confirm ConfirmModalState
	Mkdir   MkdirModalState
	Direct  DirectModalState
	Toast   *ToastState

	ActionBusy bool
}

func hasControlChars(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] < 32 || s[i] == 127 {
			return true
		}
	}
	return false
}

func validClient(name string) bool {
	return len(name) > 0 && len(name) <= 128 && clientRe.MatchString(name)
}

func validWindowIndex(val string) bool {
	return windowIndexRe.MatchString(val)
}

func validWindowID(val string) bool {
	return windowIDRe.MatchString(val)
}

func validPaneID(val string) bool {
	return paneIDRe.MatchString(val)
}

func validSafeSID(val string) bool {
	return len(val) > 0 && !strings.Contains(val, "..") && safeSIDRe.MatchString(val)
}

func isDirectAgent(agent string) bool {
	_, ok := directAgents[agent]
	return ok
}

func isValidDirectSID(sid string) bool {
	if sid == "" || sid == continueLast || sid == resumePicker {
		return true
	}
	return safeSIDRe.MatchString(sid)
}

func windowClientMode(tool, proj, sid string) string {
	tag := strings.TrimSpace(tool)
	switch tag {
	case "direct-claude":
		return "claude-direct"
	case "direct-codex":
		return "codex"
	case "direct-agy":
		return "agy"
	}
	if tag != "" {
		return "tool"
	}
	if strings.TrimSpace(proj) != "" || strings.TrimSpace(sid) != "" {
		return "claude-gw"
	}
	return ""
}

func orderClientModes(modes []string) []string {
	present := make(map[string]bool, len(modes))
	for _, m := range modes {
		present[m] = true
	}
	out := make([]string, 0, len(clientModeOrder))
	for _, m := range clientModeOrder {
		if present[m] {
			out = append(out, m)
		}
	}
	return out
}

func clientModeLabel(mode string) string {
	switch mode {
	case "claude-gw":
		return ui("client.claude_gw")
	case "claude-direct":
		return ui("client.claude_direct")
	case "codex":
		return ui("client.codex")
	case "agy":
		return ui("client.agy")
	case "tool":
		return ui("client.tool")
	default:
		return ""
	}
}

func modeSearchTerms(mode string) string {
	label := clientModeLabel(mode)
	var alias string
	switch mode {
	case "claude-gw":
		alias = ui("client.search_claude_gw")
	case "claude-direct":
		alias = ui("client.search_claude_direct")
	case "codex":
		alias = ui("client.search_codex")
	case "agy":
		alias = ui("client.search_agy")
	case "tool":
		alias = ui("client.search_tool")
	}
	return strings.TrimSpace(mode + " " + label + " " + alias)
}

func validateDirname(name string) string {
	if strings.TrimSpace(name) == "" {
		return ui("backend.dirname_empty")
	}
	if name == "." || name == ".." {
		return ui("backend.dirname_dots")
	}
	if strings.ContainsAny(name, "/\\\x00") {
		return ui("backend.dirname_separator")
	}
	if hasControlChars(name) {
		return ui("backend.dirname_control")
	}
	return ""
}

func shortPath(path, home string) string {
	if home == "" {
		home, _ = os.UserHomeDir()
	}
	if path == home {
		return "~"
	}
	if home != "" && strings.HasPrefix(path, home+string(os.PathSeparator)) {
		return "~" + path[len(home):]
	}
	return path
}

func compileQuery(query string) []string {
	if trimmed := strings.TrimSpace(query); trimmed != "" {
		return strings.Fields(strings.ToLower(trimmed))
	}
	return nil
}

func matchesTerms(terms []string, fields ...string) bool {
	if len(terms) == 0 {
		return true
	}
	var b strings.Builder
	for i, f := range fields {
		if f != "" {
			if i > 0 {
				b.WriteByte(' ')
			}
			b.WriteString(strings.ToLower(f))
		}
	}
	haystack := b.String()
	for _, t := range terms {
		if !strings.Contains(haystack, t) {
			return false
		}
	}
	return true
}

func expandUserPath(raw, home string) string {
	if raw == "~" {
		return home
	}
	if strings.HasPrefix(raw, "~/") {
		return filepath.Join(home, raw[2:])
	}
	return raw
}

func resolveStateDir(env map[string]string, home string) string {
	if v := strings.TrimSpace(env["MPCLAUDE_STATE_DIR"]); v != "" {
		return expandUserPath(v, home)
	}
	if v := strings.TrimSpace(env["MACTRL_STATE_DIR"]); v != "" {
		return expandUserPath(v, home)
	}
	return filepath.Join(home, "Library", "Application Support", "mactrl")
}

func resolveAssetsDir(env map[string]string, home string) string {
	if root := strings.TrimSpace(env["MACTRL_ASSETS_DIR"]); root != "" {
		return filepath.Join(expandUserPath(root, home), "mpclaude")
	}
	defaultDir := filepath.Join(home, ".local", "share", "mactrl", "assets", "mpclaude")
	if isDir(defaultDir) {
		return defaultDir
	}
	if mpDir := strings.TrimSpace(env["MP_TMUX_DIR"]); mpDir != "" && isDir(mpDir) {
		return mpDir
	}
	if conf := strings.TrimSpace(env["CLAUDE_SELECT_TMUX_CONF"]); conf != "" {
		parent := filepath.Dir(expandUserPath(conf, home))
		if isDir(parent) {
			return parent
		}
	}
	return defaultDir
}

func resolveTmuxBin(env map[string]string) string {
	if v := strings.TrimSpace(env["CLAUDE_SELECT_TMUX_BIN"]); v != "" {
		return v
	}
	if pathEnv := env["PATH"]; pathEnv != "" {
		for _, dir := range filepath.SplitList(pathEnv) {
			if dir == "" {
				continue
			}
			cand := filepath.Join(dir, "tmux")
			if isExecutableFile(cand) {
				return cand
			}
		}
	}
	if found, err := exec.LookPath("tmux"); err == nil && found != "" {
		return found
	}
	for _, cand := range []string{"/opt/homebrew/bin/tmux", "/usr/local/bin/tmux"} {
		if isExecutableFile(cand) {
			return cand
		}
	}
	return "tmux"
}

func isExecutableFile(path string) bool {
	info, err := os.Stat(path)
	if err != nil || info.IsDir() {
		return false
	}
	return info.Mode()&0o111 != 0
}

func isDir(path string) bool {
	info, err := os.Stat(path)
	return err == nil && info.IsDir()
}

func envMapFromEnviron() map[string]string {
	out := make(map[string]string)
	for _, entry := range os.Environ() {
		if k, v, ok := strings.Cut(entry, "="); ok {
			out[k] = v
		}
	}
	return out
}

func resolveSelfArgv(env map[string]string, home string) []string {
	if configured := strings.TrimSpace(env["CLAUDE_SELECT_SELF"]); configured != "" {
		return []string{configured}
	}
	if launchedAs != "" && isExecutableFile(launchedAs) {
		return []string{launchedAs}
	}
	if exe, err := os.Executable(); launchedAs == "" && err == nil && exe != "" && filepath.Base(exe) == "claude-select" && isExecutableFile(exe) {
		return []string{exe}
	}
	// PATH decides (a user-local build shadows the Homebrew formula's copy); the fixed
	// locations only cover callers started with a minimal PATH.
	if found, err := exec.LookPath("claude-select"); err == nil && found != "" {
		return []string{found}
	}
	brewPrefix := strings.TrimSpace(env["HOMEBREW_PREFIX"])
	if brewPrefix == "" {
		brewPrefix = "/opt/homebrew"
	}
	candidates := []string{
		filepath.Join(home, ".local", "bin", "claude-select"),
		filepath.Join(brewPrefix, "bin", "claude-select"),
		"/opt/homebrew/bin/claude-select",
		"/usr/local/bin/claude-select",
	}
	for _, cand := range candidates {
		if cand != "" && isExecutableFile(cand) {
			return []string{cand}
		}
	}
	return []string{"claude-select"}
}

func resolveToolsFile(env map[string]string, home string) string {
	if v := strings.TrimSpace(env["CLAUDE_SELECT_TOOLS_FILE"]); v != "" {
		return expandUserPath(v, home)
	}
	configHome := strings.TrimSpace(env["XDG_CONFIG_HOME"])
	if configHome != "" {
		configHome = expandUserPath(configHome, home)
	} else {
		configHome = filepath.Join(home, ".config")
	}
	userFile := filepath.Join(configHome, "mpclaude", "claude-select-tools.txt")
	if _, err := os.Lstat(userFile); err == nil {
		return userFile
	}
	return filepath.Join(resolveAssetsDir(env, home), "claude-select-tools.txt")
}

// NewSelectContext builds a SelectContext from environment variables and an optional tmux runner.
func NewSelectContext(env map[string]string, runner RunnerFunc) (*SelectContext, error) {
	if env == nil {
		env = envMapFromEnviron()
	}
	home := strings.TrimSpace(env["HOME"])
	if home == "" {
		var err error
		home, err = os.UserHomeDir()
		if err != nil || home == "" {
			return nil, errors.New("HOME is unavailable")
		}
	}
	socketPath := strings.TrimSpace(env[socketPathEnv])
	socketName := strings.TrimSpace(env["CLAUDE_SELECT_TMUX_SOCK"])
	if socketName == "" {
		socketName = defaultSocket
	}
	tmuxBin := resolveTmuxBin(env)
	tmux, err := NewSelectTmux(tmuxBin, socketName, socketPath, runner)
	if err != nil {
		return nil, err
	}
	claudeDir := strings.TrimSpace(env["CLAUDE_CONFIG_DIR"])
	if claudeDir != "" {
		claudeDir = expandUserPath(claudeDir, home)
	} else {
		claudeDir = filepath.Join(home, ".claude")
	}
	toolsFile := resolveToolsFile(env, home)
	toolsRepo := strings.TrimSpace(env["CLAUDE_SELECT_REPO"])
	if toolsRepo != "" {
		toolsRepo = expandUserPath(toolsRepo, home)
	} else {
		toolsRepo = filepath.Dir(toolsFile)
	}
	tmuxConf := strings.TrimSpace(env["CLAUDE_SELECT_TMUX_CONF"])
	if tmuxConf != "" {
		tmuxConf = expandUserPath(tmuxConf, home)
		if info, err := os.Stat(tmuxConf); err != nil || info.IsDir() {
			tmuxConf = ""
		}
	} else {
		cand := filepath.Join(resolveAssetsDir(env, home), "tmux.conf")
		if info, err := os.Stat(cand); err == nil && !info.IsDir() {
			tmuxConf = cand
		}
	}
	envCopy := make(map[string]string, len(env))
	for k, v := range env {
		envCopy[k] = v
	}
	return &SelectContext{
		Tmux:         tmux,
		SelfArgv:     resolveSelfArgv(envCopy, home),
		ClaudeDir:    claudeDir,
		ToolsFile:    toolsFile,
		ToolsRepo:    toolsRepo,
		TmuxConf:     tmuxConf,
		Home:         home,
		StateDir:     resolveStateDir(envCopy, home),
		Session:      codeSession,
		ShellSession: shellSession,
		Env:          envCopy,
	}, nil
}
