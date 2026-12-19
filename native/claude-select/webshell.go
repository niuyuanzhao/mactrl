// Single-instance standalone shell session and WebUI split-panel routing.
package main

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"regexp"
	"strconv"
	"strings"
	"time"
)

const (
	panelPath         = "/api/systerm/panel"
	panelTSHeader     = "X-Systerm-Panel-Ts"
	panelSigHeader    = "X-Systerm-Panel-Sig"
	panelTimeout      = 2 * time.Second
	minPanelKeyBytes  = 32
	shellWrapper      = `"$1" "$2"; shift 2; exec "$@" --shell-exited`
	maxPanelReplySize = 64 * 1024
)

var (
	loopbackURLRe    = regexp.MustCompile(`^http://127\.0\.0\.1:[0-9]{1,5}$`)
	clientIdentityRe = regexp.MustCompile(`^/dev/\S+ [0-9]+$`)
)

// HTTPPostFunc executes a POST request with custom headers and timeout, returning the response body.
type HTTPPostFunc func(url string, headers map[string]string, body []byte, timeout time.Duration) ([]byte, error)

type webClientRow struct {
	identity string
	url      string
	keyPath  string
	role     string
}

// signPanelRequest returns the hex HMAC-SHA256 over `timestamp + "\n" + body`.
func signPanelRequest(key []byte, timestamp string, body []byte) string {
	mac := hmac.New(sha256.New, key)
	mac.Write([]byte(timestamp))
	mac.Write([]byte{'\n'})
	mac.Write(body)
	return hex.EncodeToString(mac.Sum(nil))
}

func lookupWebClientRow(ctx *SelectContext, client string) *webClientRow {
	if client == "" || !validClient(client) {
		return nil
	}
	fmtStr := strings.Join([]string{
		"#{client_name}",
		"#{client_tty} #{client_pid}",
		"#{@cs_web_main}",
		"#{@cs_web_split}",
		"#{@cs_web_url}",
		"#{@cs_web_key}",
	}, unitSep)
	out, ok := ctx.Tmux.Out("list-clients", "-F", fmtStr)
	if !ok || out == "" {
		return nil
	}
	for _, line := range splitLines(out) {
		parts := padSplit(line, unitSep, 6)
		name, me, mainID, splitID, url, keyPath := parts[0], parts[1], parts[2], parts[3], parts[4], parts[5]
		if name != client {
			continue
		}
		if !clientIdentityRe.MatchString(me) {
			return nil
		}
		role := ""
		if me == splitID {
			role = "web-split"
		} else if me == mainID {
			role = "web-main"
		}
		return &webClientRow{
			identity: me,
			url:      url,
			keyPath:  keyPath,
			role:     role,
		}
	}
	return nil
}

// clientWebRole returns "web-main", "web-split", or "" for any other terminal.
func clientWebRole(ctx *SelectContext, client string) string {
	row := lookupWebClientRow(ctx, client)
	if row == nil {
		return ""
	}
	return row.role
}

func defaultHTTPPost(url string, headers map[string]string, body []byte, timeout time.Duration) ([]byte, error) {
	req, err := http.NewRequest(http.MethodPost, url, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	transport := &http.Transport{Proxy: nil}
	defer transport.CloseIdleConnections()
	client := &http.Client{
		Transport: transport,
		Timeout:   timeout,
	}
	resp, err := client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, fmt.Errorf("unexpected status %d", resp.StatusCode)
	}
	return io.ReadAll(io.LimitReader(resp.Body, maxPanelReplySize))
}

func isASCII(b []byte) bool {
	for _, c := range b {
		if c >= 0x80 {
			return false
		}
	}
	return true
}

func isValidPanelAction(action string) bool {
	return action == "open" || action == "close" || action == "toggle"
}

type panelRequestBody struct {
	Action    string `json:"action"`
	ClientPID int    `json:"client_pid"`
}

// webPanel asks the client's WebUI page to open, close, or toggle its split shell panel.
func webPanel(ctx *SelectContext, action, client string, postFn HTTPPostFunc, nowFn func() int64) bool {
	row := lookupWebClientRow(ctx, client)
	if row == nil || row.url == "" || row.keyPath == "" {
		return false
	}
	if !isValidPanelAction(action) || !loopbackURLRe.MatchString(row.url) {
		return false
	}
	spaceIdx := strings.LastIndexByte(row.identity, ' ')
	if spaceIdx < 0 {
		return false
	}
	pidStr := row.identity[spaceIdx+1:]
	if pidStr == "" {
		return false
	}
	for i := 0; i < len(pidStr); i++ {
		if pidStr[i] < '0' || pidStr[i] > '9' {
			return false
		}
	}
	pid, err := strconv.Atoi(pidStr)
	if err != nil {
		return false
	}

	rawKey, err := os.ReadFile(row.keyPath)
	if err != nil || !isASCII(rawKey) {
		return false
	}
	key := bytes.TrimSpace(rawKey)
	if len(key) < minPanelKeyBytes {
		return false
	}

	body, err := json.Marshal(panelRequestBody{
		Action:    action,
		ClientPID: pid,
	})
	if err != nil {
		return false
	}
	if nowFn == nil {
		nowFn = func() int64 { return time.Now().Unix() }
	}
	ts := strconv.FormatInt(nowFn(), 10)
	headers := map[string]string{
		"Content-Type": "application/json",
		panelTSHeader:  ts,
		panelSigHeader: signPanelRequest(key, ts, body),
	}
	if postFn == nil {
		postFn = defaultHTTPPost
	}
	replyBytes, err := postFn(row.url+panelPath, headers, body, panelTimeout)
	if err != nil {
		return false
	}
	if len(bytes.TrimSpace(replyBytes)) == 0 {
		return false
	}
	var reply map[string]any
	dec := json.NewDecoder(bytes.NewReader(replyBytes))
	dec.UseNumber()
	if err := dec.Decode(&reply); err != nil {
		return false
	}
	okVal, hasOK := reply["ok"].(bool)
	if !hasOK || !okVal {
		return false
	}
	delNum, hasDel := reply["delivered"].(json.Number)
	if !hasDel {
		return false
	}
	delivered, err := delNum.Int64()
	return err == nil && delivered >= 1
}

func webSplitClose(ctx *SelectContext, client string) {
	if webPanel(ctx, "close", client, nil, nil) {
		return
	}
	if validClient(client) {
		ctx.Tmux.OK("display-message", "-c", client, "--", ui("shell.split_close_hint"))
	}
}

// ensureShellSession lazily creates the standalone shell session and configures its two-row status bar.
func ensureShellSession(ctx *SelectContext) bool {
	shell := ctx.ShellSession
	if !ctx.Tmux.OK("has-session", "-t", "="+shell) {
		shBin := ""
		if ctx.Env != nil {
			shBin = ctx.Env["SHELL"]
		}
		if shBin == "" {
			shBin = "/bin/zsh"
		}
		if !isExecutableFile(shBin) {
			if isExecutableFile("/bin/zsh") {
				shBin = "/bin/zsh"
			} else {
				shBin = "/bin/sh"
			}
		}
		flag := "-l"
		if ctx.Env != nil && ctx.Env["CLAUDE_SELECT_TEST_SHELL"] != "" {
			flag = "-f"
		}
		var args []string
		if ctx.TmuxConf != "" {
			args = append(args, "-f", ctx.TmuxConf)
		}
		args = append(args, "new-session", "-d", "-s", shell, "-c", ctx.Home)
		args = append(args, ctx.spawnEnvArgs()...)
		args = append(args, "--", "/bin/sh", "-c", shellWrapper, "sh", shBin, flag)
		args = append(args, ctx.SelfArgv...)
		if !ctx.Tmux.OK(args...) {
			return false
		}
	}
	ctx.Tmux.OK("set-option", "-t", "="+shell+":", "status", "2")
	rowFallbacks := [][2]string{
		{"@cs_shell_row0", ui("shell.row0_fallback")},
		{"@cs_shell_row1", ui("shell.row1_fallback")},
	}
	for _, pair := range rowFallbacks {
		val, _ := ctx.Tmux.Out("show-options", "-gqv", pair[0])
		if strings.TrimSpace(val) == "" {
			ctx.Tmux.OK("set-option", "-g", "--", pair[0], pair[1])
		}
	}
	ctx.Tmux.OK("set-option", "-t", "="+shell+":", "status-format[0]", "#{E:@cs_shell_row0}")
	ctx.Tmux.OK("set-option", "-t", "="+shell+":", "status-format[1]", "#{E:@cs_shell_row1}")
	return true
}

func resolveClient(ctx *SelectContext, client string) string {
	if client != "" {
		if validClient(client) {
			return client
		}
		return ""
	}
	current, ok := ctx.Tmux.Out("display-message", "-p", "#{client_name}")
	if !ok {
		return ""
	}
	current = strings.TrimSpace(current)
	if validClient(current) {
		return current
	}
	return ""
}

// switchClientToCodeIfShell returns a client on the shell session back to the code session after a menu pick.
func switchClientToCodeIfShell(ctx *SelectContext, client, pane string) int {
	if client == "" && pane == "" {
		return 0
	}
	if client == "" && ctx.clientSession("", pane) != ctx.ShellSession {
		return 0
	}
	target := resolveClient(ctx, client)
	if target == "" || ctx.clientSession(target, "") != ctx.ShellSession {
		return 0
	}
	if clientWebRole(ctx, target) == "web-split" {
		if client != "" {
			webSplitClose(ctx, target)
		}
		return 0
	}
	ctx.Tmux.OK("switch-client", "-c", target, "-t", "="+ctx.Session)
	return 0
}

// toggleShell implements Ctrl-B s: web-split closes its panel, web-main toggles via HTTP, others switch sessions.
func toggleShell(ctx *SelectContext, client, pane string) int {
	if client != "" && !validClient(client) {
		return 1
	}
	target := resolveClient(ctx, client)
	if target == "" {
		return 1
	}
	current := ctx.clientSession(target, pane)
	role := clientWebRole(ctx, target)
	if role == "web-split" {
		webSplitClose(ctx, target)
		return 0
	}
	if current == ctx.ShellSession {
		ctx.closeMenuPanes(ctx.ShellSession)
		ctx.Tmux.OK("switch-client", "-c", target, "-t", "="+ctx.Session)
		return 0
	}
	if role == "web-main" && webPanel(ctx, "toggle", target, nil, nil) {
		return 0
	}
	ctx.closeMenuPanes(ctx.Session)
	if !ensureShellSession(ctx) {
		return 1
	}
	if !ctx.Tmux.OK("switch-client", "-c", target, "-t", "="+ctx.ShellSession) {
		return 1
	}
	ctx.Tmux.OK("display-message", "-c", target, "--", ui("shell.entered"))
	return 0
}

// shellBack returns a client from shell to code (never bounces into shell).
func shellBack(ctx *SelectContext, client, pane string) int {
	if client != "" && !validClient(client) {
		return 1
	}
	target := resolveClient(ctx, client)
	if target == "" {
		return 0
	}
	if clientWebRole(ctx, target) == "web-split" {
		webSplitClose(ctx, target)
		return 0
	}
	if ctx.clientSession(target, pane) != ctx.ShellSession {
		return 0
	}
	ctx.closeMenuPanes(ctx.ShellSession)
	ctx.Tmux.OK("switch-client", "-c", target, "-t", "="+ctx.Session)
	return 0
}

// openShell handles the menu `>_ Shell` action: web-main opens split panel, web-split no-ops, others switch to shell.
func openShell(ctx *SelectContext, client string) int {
	if client != "" && !validClient(client) {
		return 1
	}
	target := resolveClient(ctx, client)
	role := ""
	if target != "" {
		role = clientWebRole(ctx, target)
	}
	if role == "web-split" {
		return 0
	}
	if role == "web-main" && ctx.clientSession(target, "") != ctx.ShellSession && webPanel(ctx, "open", target, nil, nil) {
		return 0
	}
	if !ensureShellSession(ctx) {
		return 1
	}
	if target == "" {
		return 1
	}
	if !ctx.Tmux.OK("switch-client", "-c", target, "-t", "="+ctx.ShellSession) {
		return 1
	}
	ctx.Tmux.OK("display-message", "-c", target, "--", ui("shell.entered"))
	return 0
}
