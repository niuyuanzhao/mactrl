// Direct-subscription CLI launches (claude, codex, agy) and supervisor session entry.
package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
)

var (
	stripEnvPrefixes = []string{
		"ANTHROPIC_",
		"CLAUDE_CODE_",
	}

	stripEnvExact = map[string]bool{
		"CLAUDECODE":             true,
		"CLAUDE_PID":             true,
		"CLAUDE_EFFORT":          true,
		"CLAUDE_JOB_DIR":         true,
		"API_TIMEOUT_MS":         true,
		"API_FORCE_IDLE_TIMEOUT": true,
		"COLUMNS":                true,
		"LINES":                  true,
	}

	loopbackURLEnvKeys = map[string]bool{
		"OPENAI_BASE_URL": true,
		"OPENAI_API_BASE": true,
	}

	loopbackHosts = map[string]bool{
		"127.0.0.1": true,
		"localhost": true,
		"::1":       true,
		"0.0.0.0":   true,
	}

	directSettingsTopKeys = []string{
		"permissions",
		"effortLevel",
		"theme",
		"enabledPlugins",
		"extraKnownMarketplaces",
		"disableDeepLinkRegistration",
		"enableArtifact",
		"includeCoAuthoredBy",
		"cleanupPeriodDays",
		"autoMode",
		"verbose",
		"worktree",
		"skipWorkflowUsageWarning",
		"preferredNotifChannel",
	}

	gatewaySettingsEnvDrop = map[string]bool{
		"CLAUDE_CODE_SUBAGENT_MODEL":       true,
		"CLAUDE_CODE_AUTO_MODE_SERVER":     true,
		"CLAUDE_CODE_GATEWAY_HINT_HEADERS": true,
		"API_FORCE_IDLE_TIMEOUT":           true,
	}

	ucpEgressSentinelKey    = "MACTRL_UCP_EGRESS_PROXY"
	ucpEgressDefaultNoProxy = "127.0.0.1,localhost,::1"
	ucpEgressCASuffix       = "/frontdoor-ca/ca.pem"

	ucpEgressProxyKeys = map[string]bool{
		"HTTP_PROXY":  true,
		"HTTPS_PROXY": true,
		"ALL_PROXY":   true,
		"http_proxy":  true,
		"https_proxy": true,
		"all_proxy":   true,
	}

	ucpEgressNoProxyKeys = map[string]bool{
		"NO_PROXY": true,
		"no_proxy": true,
	}

	localSafetyHookMarkers = []string{
		"kill_guard.py",
		"kill_guard_hook.py",
		"mpclaude-kill-guard",
		"canvas-guard",
		"canvas_guard",
		"mpclaude-icloud-hook",
	}

	gatewayOrServiceHookMarkers = []string{
		"127.0.0.1",
		"localhost",
		"auto-mode-bridge",
		"yolonot",
		"explain-hook",
		"explain_hook",
		"/api/",
		"http://",
		"https://",
	}

	proxyEnvKeys = []string{
		"ANTHROPIC_BASE_URL",
		"ANTHROPIC_AUTH_TOKEN",
		"ANTHROPIC_API_KEY",
	}

	homebrewBinDir = "/opt/homebrew/bin"
)

type foregroundRunFunc func(argv []string, env map[string]string, cwd string) int

func isLoopbackURL(value string) bool {
	raw := strings.TrimSpace(value)
	if raw == "" {
		return false
	}
	if !strings.Contains(raw, "://") {
		raw = "http://" + raw
	}
	parsed, err := url.Parse(raw)
	if err != nil {
		return false
	}
	host := strings.ToLower(parsed.Hostname())
	return loopbackHosts[host]
}

func shouldStripEgressEnvKey(key, val, sentinel string) bool {
	if key == ucpEgressSentinelKey {
		return true
	}
	trimmed := strings.TrimSpace(val)
	if sentinel != "" {
		if ucpEgressProxyKeys[key] && trimmed == sentinel {
			return true
		}
		if ucpEgressNoProxyKeys[key] && trimmed == ucpEgressDefaultNoProxy {
			return true
		}
	}
	if key == "NODE_EXTRA_CA_CERTS" && strings.HasSuffix(filepath.ToSlash(trimmed), ucpEgressCASuffix) {
		return true
	}
	return false
}

// stripGatewayEnv returns a copy of env stripped of gateway routing, Claude parent state, and TTY size vars.
func stripGatewayEnv(env map[string]string) map[string]string {
	sentinel := strings.TrimSpace(env[ucpEgressSentinelKey])
	cleaned := make(map[string]string, len(env))
	for k, v := range env {
		if stripEnvExact[k] || shouldStripEgressEnvKey(k, v, sentinel) {
			continue
		}
		prefixed := false
		for _, p := range stripEnvPrefixes {
			if strings.HasPrefix(k, p) {
				prefixed = true
				break
			}
		}
		if prefixed {
			continue
		}
		if loopbackURLEnvKeys[k] && isLoopbackURL(v) {
			continue
		}
		cleaned[k] = v
	}
	return cleaned
}

func deepCopyJSONValue(v any) any {
	switch val := v.(type) {
	case map[string]any:
		cp := make(map[string]any, len(val))
		for k, elem := range val {
			cp[k] = deepCopyJSONValue(elem)
		}
		return cp
	case []any:
		cp := make([]any, len(val))
		for i, elem := range val {
			cp[i] = deepCopyJSONValue(elem)
		}
		return cp
	default:
		return v
	}
}

func loadClaudeSettingsObject(claudeDir string) map[string]any {
	if claudeDir == "" {
		return nil
	}
	path := filepath.Join(claudeDir, "settings.json")
	info, err := os.Lstat(path)
	if err != nil || !info.Mode().IsRegular() {
		return nil
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var doc map[string]any
	if err := dec.Decode(&doc); err != nil || doc == nil {
		return nil
	}
	return doc
}

func isLocalSafetyHookItem(item any) bool {
	m, ok := item.(map[string]any)
	if !ok {
		return false
	}
	typ, ok := m["type"].(string)
	if !ok || typ != "command" {
		return false
	}
	cmd, ok := m["command"].(string)
	if !ok || strings.TrimSpace(cmd) == "" {
		return false
	}
	lowered := strings.ToLower(cmd)
	for _, bad := range gatewayOrServiceHookMarkers {
		if strings.Contains(lowered, bad) {
			return false
		}
	}
	for _, good := range localSafetyHookMarkers {
		if strings.Contains(lowered, good) {
			return true
		}
	}
	return false
}

func filterDirectHooks(rawHooks any) map[string]any {
	hooksMap, ok := rawHooks.(map[string]any)
	if !ok {
		return nil
	}
	preEntries, ok := hooksMap["PreToolUse"].([]any)
	if !ok {
		return nil
	}
	var keptGroups []any
	for _, entry := range preEntries {
		entryMap, ok := entry.(map[string]any)
		if !ok {
			continue
		}
		if inner, hasInner := entryMap["hooks"].([]any); hasInner {
			var safeInner []any
			for _, item := range inner {
				if isLocalSafetyHookItem(item) {
					safeInner = append(safeInner, deepCopyJSONValue(item))
				}
			}
			if len(safeInner) > 0 {
				group := deepCopyJSONValue(entryMap).(map[string]any)
				group["hooks"] = safeInner
				keptGroups = append(keptGroups, group)
			}
		} else if isLocalSafetyHookItem(entryMap) {
			keptGroups = append(keptGroups, deepCopyJSONValue(entryMap))
		}
	}
	if len(keptGroups) == 0 {
		return nil
	}
	return map[string]any{"PreToolUse": keptGroups}
}

// buildClaudeDirectSettings builds a gateway-free Claude Code settings object from <claudeDir>/settings.json.
func buildClaudeDirectSettings(claudeDir string) map[string]any {
	src := loadClaudeSettingsObject(claudeDir)
	if src == nil {
		return map[string]any{}
	}
	out := make(map[string]any)
	for _, key := range directSettingsTopKeys {
		if val, ok := src[key]; ok {
			out[key] = deepCopyJSONValue(val)
		}
	}

	if rawEnv, ok := src["env"].(map[string]any); ok {
		sentinel := ""
		if rawSentinel, ok := rawEnv[ucpEgressSentinelKey].(string); ok {
			sentinel = strings.TrimSpace(rawSentinel)
		}
		filteredEnv := make(map[string]any)
		for k, v := range rawEnv {
			if strings.HasPrefix(k, "ANTHROPIC_") || gatewaySettingsEnvDrop[k] || k == ucpEgressSentinelKey {
				continue
			}
			if sv, ok := v.(string); ok && shouldStripEgressEnvKey(k, sv, sentinel) {
				continue
			}
			filteredEnv[k] = deepCopyJSONValue(v)
		}
		if len(filteredEnv) > 0 {
			out["env"] = filteredEnv
		}
	}

	if filteredHooks := filterDirectHooks(src["hooks"]); len(filteredHooks) > 0 {
		out["hooks"] = filteredHooks
	}
	return out
}

// writeClaudeDirectSettingsFile writes filtered direct-Claude settings to a private 0600 temp JSON file.
func writeClaudeDirectSettingsFile(claudeDir string, runtimeRoot string) (string, error) {
	if runtimeRoot != "" {
		if err := os.MkdirAll(runtimeRoot, 0o755); err != nil {
			return "", err
		}
	}
	data := buildClaudeDirectSettings(claudeDir)
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	enc.SetIndent("", "  ")
	if err := enc.Encode(data); err != nil {
		return "", err
	}

	f, err := os.CreateTemp(runtimeRoot, "cs-direct-claude-*.json")
	if err != nil {
		return "", err
	}
	tmpPath := f.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpPath)
		}
	}()

	if err := f.Chmod(0o600); err != nil {
		_ = f.Close()
		return "", err
	}
	if _, err := f.Write(buf.Bytes()); err != nil {
		_ = f.Close()
		return "", err
	}
	if err := f.Close(); err != nil {
		return "", err
	}
	cleanup = false
	return tmpPath, nil
}

func lookPathInEnv(binary string, env map[string]string) (string, error) {
	if pathVal, hasPath := env["PATH"]; hasPath {
		for _, dir := range filepath.SplitList(pathVal) {
			if dir == "" {
				continue
			}
			cand := filepath.Join(dir, binary)
			if isExecutableFile(cand) {
				return cand, nil
			}
		}
		return "", fmt.Errorf("%s not found on PATH: %w", binary, os.ErrNotExist)
	}
	found, err := exec.LookPath(binary)
	if err != nil {
		return "", fmt.Errorf("%s not found on PATH: %w", binary, os.ErrNotExist)
	}
	return found, nil
}

func resolveDirectBinary(binary string, env map[string]string, lookPath func(string) (string, error)) (string, error) {
	if lookPath != nil {
		if found, err := lookPath(binary); err == nil && found != "" {
			return found, nil
		}
	} else {
		if found, err := lookPathInEnv(binary, env); err == nil && found != "" {
			return found, nil
		}
	}
	if homebrewBinDir != "" {
		fallback := filepath.Join(homebrewBinDir, binary)
		if isExecutableFile(fallback) {
			return fallback, nil
		}
	}
	return "", fmt.Errorf("%s not found on PATH: %w", binary, os.ErrNotExist)
}

// buildDirectLaunch constructs (argv, childEnv) for launching a direct-subscription CLI in cwd.
func buildDirectLaunch(
	agent, cwd, claudeDir string,
	env map[string]string,
	sid, settingsFile string,
	lookPath func(string) (string, error),
) ([]string, map[string]string, error) {
	_ = claudeDir
	spec, ok := directAgents[agent]
	if !ok {
		return nil, nil, fmt.Errorf("unknown direct agent: %q", agent)
	}
	if !isValidDirectSID(sid) {
		return nil, nil, fmt.Errorf("invalid session id: %q", sid)
	}

	childEnv := stripGatewayEnv(env)
	exe, err := resolveDirectBinary(spec.Binary, childEnv, lookPath)
	if err != nil {
		return nil, nil, err
	}

	var argv []string
	switch spec.ID {
	case "claude":
		if _, inTmux := childEnv["TMUX"]; inTmux {
			if _, hasCT := childEnv["COLORTERM"]; !hasCT {
				childEnv["COLORTERM"] = "truecolor"
			}
			tc := "1"
			if v, hasTC := env["CLAUDE_CODE_TMUX_TRUECOLOR"]; hasTC {
				tc = v
			}
			childEnv["CLAUDE_CODE_TMUX_TRUECOLOR"] = tc
		}
		argv = []string{exe, "--setting-sources", "project,local"}
		if settingsFile != "" {
			argv = append(argv, "--settings", settingsFile)
		}
		switch sid {
		case continueLast:
			argv = append(argv, "--continue")
		case resumePicker:
			argv = append(argv, "--resume")
		default:
			if sid != "" {
				argv = append(argv, "--resume", sid)
			}
		}
	case "codex":
		switch sid {
		case continueLast:
			argv = []string{exe, "resume", "-C", cwd, "--last"}
		case resumePicker:
			argv = []string{exe, "resume", "-C", cwd, "--all"}
		default:
			if sid != "" {
				argv = []string{exe, "resume", "-C", cwd, sid}
			} else {
				argv = []string{exe}
			}
		}
	default:
		switch sid {
		case continueLast, resumePicker:
			argv = []string{exe, "--continue"}
		default:
			if sid != "" {
				argv = []string{exe, "--resume", sid}
			} else {
				argv = []string{exe}
			}
		}
	}

	return argv, childEnv, nil
}

func envMapToSlice(env map[string]string) []string {
	if env == nil {
		return os.Environ()
	}
	keys := make([]string, 0, len(env))
	for k := range env {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	out := make([]string, 0, len(keys))
	for _, k := range keys {
		out = append(out, k+"="+env[k])
	}
	return out
}

func copyEnvMap(env map[string]string) map[string]string {
	if env == nil {
		return envMapFromEnviron()
	}
	cp := make(map[string]string, len(env))
	for k, v := range env {
		cp[k] = v
	}
	return cp
}

func runForegroundCmd(argv []string, env map[string]string, cwd string) int {
	if len(argv) == 0 {
		return 127
	}
	cmd := exec.Command(argv[0], argv[1:]...)
	cmd.Dir = cwd
	cmd.Env = envMapToSlice(env)
	cmd.Stdin = os.Stdin
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	err := cmd.Run()
	if err == nil {
		return 0
	}
	var exitErr *exec.ExitError
	if errors.As(err, &exitErr) {
		return exitErr.ExitCode()
	}
	return 127
}

func runDirectAgentWith(
	agent, cwd, claudeDir string,
	env map[string]string,
	sid string,
	runFn foregroundRunFunc,
	lookPath func(string) (string, error),
) int {
	if !isDirectAgent(agent) {
		fmt.Fprintf(os.Stderr, "direct-agent: unknown agent %q\n", agent)
		return 2
	}
	if !isValidDirectSID(sid) {
		fmt.Fprintf(os.Stderr, "direct-agent: invalid session id %q\n", sid)
		return 2
	}
	sourceEnv := copyEnvMap(env)
	settingsFile := ""
	if agent == "claude" {
		var err error
		settingsFile, err = writeClaudeDirectSettingsFile(claudeDir, "")
		if err != nil {
			fmt.Fprintf(os.Stderr, "direct-agent: %v\n", err)
			return 1
		}
		defer func() {
			_ = os.Remove(settingsFile)
		}()
	}
	argv, childEnv, err := buildDirectLaunch(agent, cwd, claudeDir, sourceEnv, sid, settingsFile, lookPath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "direct-agent: %v\n", err)
		if errors.Is(err, os.ErrNotExist) {
			return 127
		}
		return 2
	}
	if runFn == nil {
		runFn = runForegroundCmd
	}
	return runFn(argv, childEnv, cwd)
}

// runDirectAgent launches a direct-subscription CLI and cleans up any temporary Claude settings file.
func runDirectAgent(agent, cwd, claudeDir string, env map[string]string, sid string) int {
	return runDirectAgentWith(agent, cwd, claudeDir, env, sid, nil, nil)
}

// enterDirect runs a direct-subscription CLI inside a tmux window and finishes window exit cleanup.
func enterDirect(ctx *SelectContext, agent, path, sid string) int {
	source := copyEnvMap(ctx.Env)
	cwd := path
	if !isDir(cwd) {
		cwd = ctx.Home
	}
	rc := runDirectAgent(agent, cwd, ctx.ClaudeDir, source, sid)
	return finishWindowExit(ctx, rc)
}

func loadProxyEnv(claudeDir string, env map[string]string) map[string]string {
	doc := loadClaudeSettingsObject(claudeDir)
	if doc == nil {
		return nil
	}
	block, ok := doc["env"].(map[string]any)
	if !ok {
		return nil
	}
	out := make(map[string]string)
	for _, k := range proxyEnvKeys {
		if env[k] != "" {
			continue
		}
		if val, ok := block[k].(string); ok && val != "" {
			out[k] = val
		}
	}
	return out
}

func resolveSupervisorArgv(env map[string]string, home string) []string {
	if configured := strings.TrimSpace(env["CLAUDE_SELECT_SUPERVISOR"]); configured != "" {
		if fields := strings.Fields(configured); len(fields) > 0 {
			return fields
		}
	}
	if home != "" {
		localBin := filepath.Join(home, ".local", "bin", "claude-session-supervisor")
		if isExecutableFile(localBin) {
			return []string{localBin}
		}
	}
	if found, err := lookPathInEnv("claude-session-supervisor", env); err == nil && found != "" {
		return []string{found}
	}
	py := strings.TrimSpace(env["MP_PYTHON"])
	if py == "" && home != "" {
		cand := filepath.Join(home, ".local", "bin", "python3")
		if isExecutableFile(cand) {
			py = cand
		}
	}
	if py == "" {
		py = "python3"
	}
	return []string{py, "-m", "mpclaude.session_supervisor"}
}

func enterSessionWith(
	ctx *SelectContext,
	path, mode, sid string,
	runFn foregroundRunFunc,
	in io.Reader,
	out, errOut io.Writer,
) int {
	source := copyEnvMap(ctx.Env)
	cwd := path
	if !isDir(cwd) {
		cwd = ctx.Home
	}
	childEnv := copyEnvMap(source)
	for k, v := range loadProxyEnv(ctx.ClaudeDir, source) {
		childEnv[k] = v
	}
	if _, inTmux := childEnv["TMUX"]; inTmux {
		if _, hasCT := childEnv["COLORTERM"]; !hasCT {
			childEnv["COLORTERM"] = "truecolor"
		}
		if _, hasTC := childEnv["CLAUDE_CODE_TMUX_TRUECOLOR"]; !hasTC {
			childEnv["CLAUDE_CODE_TMUX_TRUECOLOR"] = "1"
		}
	}

	var rc int
	if (mode != "new" && mode != "resume") || (sid != "" && !validSafeSID(sid)) {
		rc = 2
		fmt.Fprintln(errOut, ui("cli.bad_enter", "mode", mode))
	} else {
		prefix := resolveSupervisorArgv(source, ctx.Home)
		argv := append([]string{}, prefix...)
		argv = append(argv, "enter", "--cwd", cwd, "--mode", mode)
		if sid != "" {
			argv = append(argv, "--session-id", sid)
		}
		if runFn == nil {
			runFn = runForegroundCmd
		}
		rc = runFn(argv, childEnv, cwd)
	}
	return finishWindowExitWith(ctx, rc, in, out)
}

// enterSession runs the session supervisor foreground in a tmux window and finishes window exit cleanup.
func enterSession(ctx *SelectContext, path, mode, sid string) int {
	return enterSessionWith(ctx, path, mode, sid, nil, os.Stdin, os.Stdout, os.Stderr)
}

func finishWindowExitWith(ctx *SelectContext, rc int, in io.Reader, out io.Writer) int {
	if rc != 0 {
		fmt.Fprintln(out, ui("banner.enter_failed", "rc", strconv.Itoa(rc)))
		if in != nil {
			_, _ = bufio.NewReader(in).ReadString('\n')
		}
	}
	pane := ""
	if ctx.Env != nil {
		pane = ctx.Env["TMUX_PANE"]
	} else {
		pane = os.Getenv("TMUX_PANE")
	}
	if validPaneID(pane) {
		if outStr, ok := ctx.Tmux.Out("display-message", "-p", "-t", pane, "#{session_name}\t#{window_id}"); ok {
			parts := padSplit(strings.TrimRight(outStr, "\n"), "\t", 2)
			sess, wid := parts[0], parts[1]
			if sess == ctx.Session && validWindowID(wid) {
				selectFallbackBeforeLeave(ctx, wid, true)
			}
		}
	}
	return 0
}

// finishWindowExit holds the window on non-zero rc and selects the fallback work window or home 0.
func finishWindowExit(ctx *SelectContext, rc int) int {
	return finishWindowExitWith(ctx, rc, os.Stdin, os.Stdout)
}
