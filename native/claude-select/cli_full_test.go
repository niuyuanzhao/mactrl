// Unit tests for direct-subscription launches and full CLI commands.
package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

func TestStripGatewayEnv(t *testing.T) {
	in := map[string]string{
		"PATH":                       "/usr/bin:/bin",
		"HOME":                       "/tmp/home",
		"ANTHROPIC_BASE_URL":         "http://127.0.0.1:4000",
		"ANTHROPIC_API_KEY":          "sk-test",
		"ANTHROPIC_AUTH_TOKEN":       "tok-test",
		"CLAUDE_CODE_SUBAGENT_MODEL": "subagent",
		"CLAUDE_CODE_TMUX_TRUECOLOR": "1",
		"CLAUDECODE":                 "1",
		"CLAUDE_PID":                 "12345",
		"CLAUDE_EFFORT":              "high",
		"CLAUDE_JOB_DIR":             "/tmp/job",
		"API_TIMEOUT_MS":             "600000",
		"API_FORCE_IDLE_TIMEOUT":     "30",
		"COLUMNS":                    "120",
		"LINES":                      "40",
		"OPENAI_BASE_URL":            "http://127.0.0.1:8080/v1",
		"OPENAI_API_BASE":            "http://localhost:8080/v1",
		"KEEP_ME":                    "yes",
	}

	got := stripGatewayEnv(in)

	want := map[string]string{
		"PATH":    "/usr/bin:/bin",
		"HOME":    "/tmp/home",
		"KEEP_ME": "yes",
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("stripGatewayEnv mismatch:\n got: %#v\nwant: %#v", got, want)
	}
	// Ensure original map was not mutated.
	if in["ANTHROPIC_BASE_URL"] == "" {
		t.Fatal("stripGatewayEnv mutated input map")
	}

	// Non-loopback OPENAI_BASE_URL must be preserved; IPv6/0.0.0.0 loopback stripped.
	remote := stripGatewayEnv(map[string]string{
		"OPENAI_BASE_URL": "https://api.openai.com/v1",
		"OPENAI_API_BASE": "http://[::1]:4000/v1",
	})
	if remote["OPENAI_BASE_URL"] != "https://api.openai.com/v1" {
		t.Fatalf("expected remote OPENAI_BASE_URL preserved, got %#v", remote)
	}
	if _, exists := remote["OPENAI_API_BASE"]; exists {
		t.Fatalf("expected IPv6 loopback OPENAI_API_BASE stripped, got %#v", remote)
	}

	bare := stripGatewayEnv(map[string]string{
		"OPENAI_BASE_URL": "0.0.0.0:9000",
	})
	if _, exists := bare["OPENAI_BASE_URL"]; exists {
		t.Fatalf("expected 0.0.0.0 loopback stripped, got %#v", bare)
	}
}

const testEgressProxy = "http://127.0.0.1:9223"

func managedEgressEnv() map[string]string {
	return map[string]string{
		"MACTRL_UCP_EGRESS_PROXY": " " + testEgressProxy + " ",
		"HTTP_PROXY":              testEgressProxy,
		"HTTPS_PROXY":             " " + testEgressProxy + " ",
		"ALL_PROXY":               testEgressProxy,
		"http_proxy":              testEgressProxy,
		"https_proxy":             testEgressProxy,
		"all_proxy":               testEgressProxy,
		"NO_PROXY":                " 127.0.0.1,localhost,::1 ",
		"no_proxy":                "127.0.0.1,localhost,::1",
		"NODE_EXTRA_CA_CERTS":     " /var/lib/gateway/frontdoor-ca/ca.pem ",
	}
}

func TestDirectEgressFiltering(t *testing.T) {
	userEnv := map[string]string{
		"HTTPS_PROXY":         "http://127.0.0.1:7890",
		"NO_PROXY":            "corp.local",
		"NODE_EXTRA_CA_CERTS": "/etc/ssl/corp.pem",
	}
	withSentinel := maps.Clone(userEnv)
	withSentinel["MACTRL_UCP_EGRESS_PROXY"] = testEgressProxy
	withSentinel["HTTP_PROXY"] = testEgressProxy
	withSentinel["no_proxy"] = "127.0.0.1,localhost,::1"
	withoutSentinel := maps.Clone(userEnv)
	withoutSentinel["HTTP_PROXY"] = testEgressProxy
	withoutSentinel["no_proxy"] = "127.0.0.1,localhost,::1"
	blankSentinel := maps.Clone(withoutSentinel)
	blankSentinel["MACTRL_UCP_EGRESS_PROXY"] = " \t "
	caWithoutSentinel := maps.Clone(withoutSentinel)
	caWithoutSentinel["NODE_EXTRA_CA_CERTS"] = "/var/lib/gateway/frontdoor-ca/ca.pem"
	wantWithoutCA := maps.Clone(withoutSentinel)
	delete(wantWithoutCA, "NODE_EXTRA_CA_CERTS")

	cases := []struct {
		name string
		env  map[string]string
		want map[string]string
	}{
		{"managed egress only", managedEgressEnv(), nil},
		{"managed and user egress", withSentinel, userEnv},
		{"missing sentinel", withoutSentinel, withoutSentinel},
		{"blank sentinel", blankSentinel, withoutSentinel},
		{"managed CA without sentinel", caWithoutSentinel, wantWithoutCA},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Run("process env", func(t *testing.T) {
				in := maps.Clone(tc.env)
				if got := stripGatewayEnv(in); !maps.Equal(got, tc.want) {
					t.Errorf("stripGatewayEnv() = %v; want %v", got, tc.want)
				}
				if !maps.Equal(in, tc.env) {
					t.Error("stripGatewayEnv mutated its input")
				}
			})
			t.Run("settings env", func(t *testing.T) {
				settings := directSettingsForTestEnv(t, tc.env)
				if len(tc.want) == 0 {
					if _, ok := settings["env"]; ok {
						t.Errorf("expected settings without env, got %v", settings)
					}
					return
				}
				want := make(map[string]any, len(tc.want))
				for k, v := range tc.want {
					want[k] = v
				}
				if !reflect.DeepEqual(settings["env"], want) {
					t.Errorf("settings env = %v; want %v", settings["env"], want)
				}
			})
		})
	}
}

func TestBuildDirectSettingsNonStringEgress(t *testing.T) {
	settings := directSettingsForTestEnv(t, map[string]any{
		"MACTRL_UCP_EGRESS_PROXY": true,
		"HTTPS_PROXY":             testEgressProxy,
		"NO_PROXY":                "127.0.0.1,localhost,::1",
		"NODE_EXTRA_CA_CERTS":     nil,
	})
	want := map[string]any{
		"HTTPS_PROXY":         testEgressProxy,
		"NO_PROXY":            "127.0.0.1,localhost,::1",
		"NODE_EXTRA_CA_CERTS": nil,
	}
	if !reflect.DeepEqual(settings["env"], want) {
		t.Errorf("settings env = %v; want %v", settings["env"], want)
	}
}

func directSettingsForTestEnv(t *testing.T, env any) map[string]any {
	t.Helper()
	claudeDir := t.TempDir()
	raw, err := json.Marshal(map[string]any{"env": env})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(claudeDir, "settings.json"), raw, 0o600); err != nil {
		t.Fatal(err)
	}
	return buildClaudeDirectSettings(claudeDir)
}

func TestBuildDirectSettings(t *testing.T) {
	claudeDir := t.TempDir()
	settings := map[string]any{
		"theme":             "dark",
		"effortLevel":       "high",
		"cleanupPeriodDays": 30,
		"permissions": map[string]any{
			"allow": []string{"Read"},
		},
		"unknownGatewayKey": "should-be-dropped",
		"env": map[string]any{
			"ANTHROPIC_BASE_URL":               "http://127.0.0.1:4000",
			"ANTHROPIC_AUTH_TOKEN":             "secret",
			"CLAUDE_CODE_SUBAGENT_MODEL":       "subagent",
			"CLAUDE_CODE_AUTO_MODE_SERVER":     "http://127.0.0.1:8850",
			"CLAUDE_CODE_GATEWAY_HINT_HEADERS": "1",
			"API_FORCE_IDLE_TIMEOUT":           "60",
			"DISABLE_AUTOUPDATER":              "1",
			"CUSTOM_SAFE_FLAG":                 "on",
		},
		"hooks": map[string]any{
			"PostToolUse": []any{
				map[string]any{"type": "command", "command": "/usr/local/bin/mpclaude-kill-guard"},
			},
			"PreToolUse": []any{
				map[string]any{
					"matcher": "Bash",
					"hooks": []any{
						map[string]any{"type": "command", "command": "/opt/bin/mpclaude-kill-guard"},
						map[string]any{"type": "command", "command": "python3 /opt/hooks/kill_guard.py --strict"},
						map[string]any{"type": "command", "command": "curl http://127.0.0.1:8850/api/hook"},
						map[string]any{"type": "command", "command": "/opt/bin/auto-mode-bridge --check"},
						map[string]any{"type": "command", "command": "/opt/bin/mpclaude-kill-guard http://localhost:9999"},
						map[string]any{"type": "command", "command": "/opt/bin/explain_hook --notify"},
					},
				},
				map[string]any{
					"matcher": "Read",
					"hooks": []any{
						map[string]any{"type": "command", "command": "/opt/bin/yolonot --eval"},
					},
				},
				map[string]any{
					"type":    "command",
					"command": "/opt/bin/mpclaude-icloud-hook",
				},
			},
		},
	}
	raw, err := json.Marshal(settings)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(claudeDir, "settings.json"), raw, 0o600); err != nil {
		t.Fatal(err)
	}

	got := buildClaudeDirectSettings(claudeDir)

	if got["theme"] != "dark" || got["effortLevel"] != "high" {
		t.Fatalf("expected top-level keys preserved, got %#v", got)
	}
	if _, exists := got["unknownGatewayKey"]; exists {
		t.Fatal("expected unknown top-level key dropped")
	}

	envMap, ok := got["env"].(map[string]any)
	if !ok {
		t.Fatalf("expected env map, got %#v", got["env"])
	}
	if envMap["DISABLE_AUTOUPDATER"] != "1" || envMap["CUSTOM_SAFE_FLAG"] != "on" {
		t.Fatalf("expected non-gateway env keys kept, got %#v", envMap)
	}
	for _, dropped := range []string{
		"ANTHROPIC_BASE_URL",
		"ANTHROPIC_AUTH_TOKEN",
		"CLAUDE_CODE_SUBAGENT_MODEL",
		"CLAUDE_CODE_AUTO_MODE_SERVER",
		"CLAUDE_CODE_GATEWAY_HINT_HEADERS",
		"API_FORCE_IDLE_TIMEOUT",
	} {
		if _, exists := envMap[dropped]; exists {
			t.Fatalf("expected %s dropped from settings.env", dropped)
		}
	}

	hooksMap, ok := got["hooks"].(map[string]any)
	if !ok {
		t.Fatalf("expected hooks map, got %#v", got["hooks"])
	}
	if _, hasPost := hooksMap["PostToolUse"]; hasPost {
		t.Fatal("expected PostToolUse dropped")
	}
	pre, ok := hooksMap["PreToolUse"].([]any)
	if !ok || len(pre) != 2 {
		t.Fatalf("expected 2 PreToolUse groups kept, got %#v", hooksMap["PreToolUse"])
	}
	firstGroup := pre[0].(map[string]any)
	inner := firstGroup["hooks"].([]any)
	if len(inner) != 2 {
		t.Fatalf("expected 2 safe inner hooks in first group, got %#v", inner)
	}
	secondGroup := pre[1].(map[string]any)
	if secondGroup["command"] != "/opt/bin/mpclaude-icloud-hook" {
		t.Fatalf("expected top-level icloud safety hook kept, got %#v", secondGroup)
	}

	// Verify writeClaudeDirectSettingsFile permissions, formatting, and non-HTML escaping.
	runtimeRoot := filepath.Join(t.TempDir(), "rt")
	writtenPath, err := writeClaudeDirectSettingsFile(claudeDir, runtimeRoot)
	if err != nil {
		t.Fatalf("writeClaudeDirectSettingsFile failed: %v", err)
	}
	info, err := os.Stat(writtenPath)
	if err != nil {
		t.Fatal(err)
	}
	if perm := info.Mode().Perm(); perm != 0o600 {
		t.Fatalf("expected mode 0600, got %o", perm)
	}
	content, err := os.ReadFile(writtenPath)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.HasSuffix(string(content), "\n") {
		t.Fatal("expected trailing newline in written settings file")
	}
	if !strings.Contains(string(content), "  \"theme\": \"dark\"") {
		t.Fatalf("expected 2-space indented JSON, got:\n%s", string(content))
	}
	if !strings.HasPrefix(filepath.Base(writtenPath), "cs-direct-claude-") {
		t.Fatalf("unexpected temp filename: %s", writtenPath)
	}
}

func TestBuildDirectLaunch(t *testing.T) {
	claudeDir := t.TempDir()
	cwd := t.TempDir()
	fakeLook := func(bin string) (string, error) {
		return "/fake/bin/" + bin, nil
	}

	baseEnv := map[string]string{
		"PATH":                       "/usr/bin",
		"TMUX":                       "/tmp/tmux-501/claude,123,0",
		"ANTHROPIC_BASE_URL":         "http://127.0.0.1:4000",
		"CLAUDE_CODE_SUBAGENT_MODEL": "subagent",
		"CLAUDE_CODE_TMUX_TRUECOLOR": "1",
		"COLUMNS":                    "100",
		"MACTRL_UCP_EGRESS_PROXY":    testEgressProxy,
		"HTTP_PROXY":                 testEgressProxy,
		"HTTPS_PROXY":                testEgressProxy,
		"ALL_PROXY":                  testEgressProxy,
		"NO_PROXY":                   "127.0.0.1,localhost,::1",
		"NODE_EXTRA_CA_CERTS":        "/var/lib/gateway/frontdoor-ca/ca.pem",
	}

	cases := []struct {
		name         string
		agent        string
		sid          string
		settingsFile string
		wantArgv     []string
	}{
		{
			name:         "claude new with settings",
			agent:        "claude",
			sid:          "",
			settingsFile: "/tmp/cs-direct.json",
			wantArgv:     []string{"/fake/bin/claude", "--setting-sources", "project,local", "--settings", "/tmp/cs-direct.json"},
		},
		{
			name:     "claude @last",
			agent:    "claude",
			sid:      continueLast,
			wantArgv: []string{"/fake/bin/claude", "--setting-sources", "project,local", "--continue"},
		},
		{
			name:     "claude @pick",
			agent:    "claude",
			sid:      resumePicker,
			wantArgv: []string{"/fake/bin/claude", "--setting-sources", "project,local", "--resume"},
		},
		{
			name:     "claude concrete sid",
			agent:    "claude",
			sid:      "sess-123",
			wantArgv: []string{"/fake/bin/claude", "--setting-sources", "project,local", "--resume", "sess-123"},
		},
		{
			name:     "codex new",
			agent:    "codex",
			sid:      "",
			wantArgv: []string{"/fake/bin/codex"},
		},
		{
			name:     "codex @last",
			agent:    "codex",
			sid:      continueLast,
			wantArgv: []string{"/fake/bin/codex", "resume", "-C", cwd, "--last"},
		},
		{
			name:     "codex @pick",
			agent:    "codex",
			sid:      resumePicker,
			wantArgv: []string{"/fake/bin/codex", "resume", "-C", cwd, "--all"},
		},
		{
			name:     "codex concrete sid",
			agent:    "codex",
			sid:      "thr-99",
			wantArgv: []string{"/fake/bin/codex", "resume", "-C", cwd, "thr-99"},
		},
		{
			name:     "agy new",
			agent:    "agy",
			sid:      "",
			wantArgv: []string{"/fake/bin/agy"},
		},
		{
			name:     "agy @last",
			agent:    "agy",
			sid:      continueLast,
			wantArgv: []string{"/fake/bin/agy", "--continue"},
		},
		{
			name:     "agy @pick",
			agent:    "agy",
			sid:      resumePicker,
			wantArgv: []string{"/fake/bin/agy", "--continue"},
		},
		{
			name:     "agy concrete sid",
			agent:    "agy",
			sid:      "conv-42",
			wantArgv: []string{"/fake/bin/agy", "--resume", "conv-42"},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			argv, childEnv, err := buildDirectLaunch(tc.agent, cwd, claudeDir, baseEnv, tc.sid, tc.settingsFile, fakeLook)
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if !reflect.DeepEqual(argv, tc.wantArgv) {
				t.Fatalf("argv mismatch:\n got: %#v\nwant: %#v", argv, tc.wantArgv)
			}
			if _, exists := childEnv["ANTHROPIC_BASE_URL"]; exists {
				t.Fatal("expected ANTHROPIC_BASE_URL stripped")
			}
			if _, exists := childEnv["COLUMNS"]; exists {
				t.Fatal("expected COLUMNS stripped")
			}
			for _, dropped := range []string{
				"MACTRL_UCP_EGRESS_PROXY",
				"HTTP_PROXY",
				"HTTPS_PROXY",
				"ALL_PROXY",
				"NO_PROXY",
				"NODE_EXTRA_CA_CERTS",
			} {
				if _, exists := childEnv[dropped]; exists {
					t.Fatalf("expected %s stripped from direct child env", dropped)
				}
			}
			if tc.agent == "claude" {
				if childEnv["COLORTERM"] != "truecolor" {
					t.Fatalf("expected COLORTERM=truecolor, got %q", childEnv["COLORTERM"])
				}
				if childEnv["CLAUDE_CODE_TMUX_TRUECOLOR"] != "1" {
					t.Fatalf("expected CLAUDE_CODE_TMUX_TRUECOLOR=1, got %q", childEnv["CLAUDE_CODE_TMUX_TRUECOLOR"])
				}
			}
		})
	}

	// Verify /opt/homebrew/bin fallback when lookPath fails.
	fakeBrew := t.TempDir()
	fakeClaude := filepath.Join(fakeBrew, "claude")
	if err := os.WriteFile(fakeClaude, []byte("#!/bin/sh\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	origBrew := homebrewBinDir
	homebrewBinDir = fakeBrew
	defer func() { homebrewBinDir = origBrew }()

	missLook := func(string) (string, error) { return "", errors.New("not found") }
	argv, _, err := buildDirectLaunch("claude", cwd, claudeDir, baseEnv, "", "", missLook)
	if err != nil {
		t.Fatalf("expected homebrew fallback to succeed, got %v", err)
	}
	if argv[0] != fakeClaude {
		t.Fatalf("expected %q, got %q", fakeClaude, argv[0])
	}

	// Unknown agent & invalid sid fail.
	if _, _, err := buildDirectLaunch("unknown", cwd, claudeDir, baseEnv, "", "", fakeLook); err == nil {
		t.Fatal("expected error for unknown agent")
	}
	if _, _, err := buildDirectLaunch("claude", cwd, claudeDir, baseEnv, "../bad", "", fakeLook); err == nil {
		t.Fatal("expected error for invalid sid")
	}

	// Verify runDirectAgentWith cleans up its temporary settings file.
	var seenSettings string
	rc := runDirectAgentWith("claude", cwd, claudeDir, baseEnv, "", func(argv []string, env map[string]string, runCWD string) int {
		for i := 0; i+1 < len(argv); i++ {
			if argv[i] == "--settings" {
				seenSettings = argv[i+1]
			}
		}
		if seenSettings == "" || !isRegularFile(seenSettings) {
			t.Errorf("expected existing settings file during run, got %q", seenSettings)
		}
		return 0
	}, fakeLook)
	if rc != 0 {
		t.Fatalf("expected rc=0, got %d", rc)
	}
	if seenSettings == "" {
		t.Fatal("expected --settings path passed to claude")
	}
	if _, err := os.Stat(seenSettings); !os.IsNotExist(err) {
		t.Fatalf("expected temp settings file removed after exit, err=%v", err)
	}
}

func TestBuildDirectEnterSession(t *testing.T) {
	sr := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{match: matchPrefix("display-message", "-p", "-t", "%5", "#{window_id}"), res: ProcResult{Stdout: []byte("@2\n")}},
			{match: matchPrefix("list-windows"), res: ProcResult{Stdout: []byte("1\t@1\n2\t@2\n")}},
		},
	}
	ctx := newTestCtx(t, sr.fn, map[string]string{
		"TMUX":                     "/tmp/tmux-501/claude,10,0",
		"TMUX_PANE":                "%5",
		"CLAUDE_SELECT_SUPERVISOR": "/fake/sup --flag",
		"ANTHROPIC_API_KEY":        "already-set",
	})
	settingsBytes := []byte(`{"env":{"ANTHROPIC_BASE_URL":"http://127.0.0.1:4000","ANTHROPIC_API_KEY":"from-settings"}}`)
	if err := os.WriteFile(filepath.Join(ctx.ClaudeDir, "settings.json"), settingsBytes, 0o600); err != nil {
		t.Fatal(err)
	}

	projDir := t.TempDir()
	var gotArgv []string
	var gotEnv map[string]string
	var out, errOut bytes.Buffer

	rc := enterSessionWith(ctx, projDir, "resume", "abc-123", func(argv []string, env map[string]string, cwd string) int {
		gotArgv = argv
		gotEnv = env
		return 0
	}, strings.NewReader(""), &out, &errOut)
	if rc != 0 {
		t.Fatalf("expected rc=0, got %d", rc)
	}
	wantArgv := []string{"/fake/sup", "--flag", "enter", "--cwd", projDir, "--mode", "resume", "--session-id", "abc-123"}
	if !reflect.DeepEqual(gotArgv, wantArgv) {
		t.Fatalf("supervisor argv mismatch:\n got: %#v\nwant: %#v", gotArgv, wantArgv)
	}
	if gotEnv["ANTHROPIC_BASE_URL"] != "http://127.0.0.1:4000" {
		t.Fatalf("expected proxy base url loaded, got %q", gotEnv["ANTHROPIC_BASE_URL"])
	}
	if gotEnv["ANTHROPIC_API_KEY"] != "already-set" {
		t.Fatalf("expected existing env key preserved, got %q", gotEnv["ANTHROPIC_API_KEY"])
	}
	if gotEnv["COLORTERM"] != "truecolor" || gotEnv["CLAUDE_CODE_TMUX_TRUECOLOR"] != "1" {
		t.Fatalf("expected truecolor vars set inside tmux, got COLORTERM=%q TC=%q",
			gotEnv["COLORTERM"], gotEnv["CLAUDE_CODE_TMUX_TRUECOLOR"])
	}

	// Invalid mode prints cli.bad_enter and waits on stdin via finishWindowExit.
	out.Reset()
	errOut.Reset()
	enterSessionWith(ctx, projDir, "bogus", "", nil, strings.NewReader("\n"), &out, &errOut)
	if !strings.Contains(errOut.String(), "bogus") {
		t.Fatalf("expected bad_enter error on stderr, got %q", errOut.String())
	}
	if !strings.Contains(out.String(), "2") {
		t.Fatalf("expected enter_failed banner with rc=2 on stdout, got %q", out.String())
	}
}

func TestWebClientEnvAndNote(t *testing.T) {
	env := map[string]string{
		"CLAUDE_SELECT_CLIENT_ROLE":      "web-split",
		"CLAUDE_SELECT_WEB_URL":          "http://127.0.0.1:8850",
		"CLAUDE_SELECT_WEB_KEY":          "/tmp/panel.key",
		"CLAUDE_SELECT_NATIVE_SELECTION": "1",
		"KEEP":                           "ok",
	}
	web := takeWebClientEnv(env)
	if web.role != "web-split" || web.url != "http://127.0.0.1:8850" || web.keyPath != "/tmp/panel.key" || web.nativeSelection != "1" {
		t.Fatalf("unexpected webClientEnv: %+v", web)
	}
	for _, popped := range []string{
		"CLAUDE_SELECT_CLIENT_ROLE",
		"CLAUDE_SELECT_WEB_URL",
		"CLAUDE_SELECT_WEB_KEY",
		"CLAUDE_SELECT_NATIVE_SELECTION",
	} {
		if _, exists := env[popped]; exists {
			t.Fatalf("expected %s popped from env", popped)
		}
	}
	if env["KEEP"] != "ok" {
		t.Fatal("expected unrelated env var preserved")
	}

	sr := &scriptedRunner{t: t}
	ctx := newTestCtx(t, sr.fn, nil)
	if !noteWebClient(ctx, web, "/dev/ttys009", 4321) {
		t.Fatal("expected noteWebClient to succeed")
	}
	if len(sr.calls) != 3 {
		t.Fatalf("expected 3 set-option calls, got %d: %#v", len(sr.calls), sr.calls)
	}
	wantOpt := []string{"/usr/bin/tmux", "-L", "claude", "set-option", "-s", "--", "@cs_web_split", "/dev/ttys009 4321"}
	if !reflect.DeepEqual(sr.calls[0], wantOpt) {
		t.Fatalf("first call mismatch:\n got: %#v\nwant: %#v", sr.calls[0], wantOpt)
	}

	// Reject unknown role or non-/dev/ tty.
	if noteWebClient(ctx, webClientEnv{role: "other"}, "/dev/ttys009", 10) {
		t.Fatal("expected false for unknown role")
	}
	if noteWebClient(ctx, webClientEnv{role: "web-main"}, "/tmp/not-a-tty", 10) {
		t.Fatal("expected false for non-/dev/ tty")
	}

	// sourceNativeSelection reads <assetsDir>/tmux-native-selection.conf.
	assetsRoot := t.TempDir()
	confDir := filepath.Join(assetsRoot, "mpclaude")
	if err := os.MkdirAll(confDir, 0o755); err != nil {
		t.Fatal(err)
	}
	confFile := filepath.Join(confDir, "tmux-native-selection.conf")
	if err := os.WriteFile(confFile, []byte("# test\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	ctx.Env["MACTRL_ASSETS_DIR"] = assetsRoot
	sr.calls = nil
	if !sourceNativeSelection(ctx, web) {
		t.Fatal("expected sourceNativeSelection to succeed")
	}
	if len(sr.calls) != 1 || sr.calls[0][len(sr.calls[0])-1] != confFile {
		t.Fatalf("expected source-file %s, got %#v", confFile, sr.calls)
	}
}

func TestTmuxContextIsLive(t *testing.T) {
	sock := "/tmp/tmux-501/claude"
	tty := "/dev/ttys004"

	// Live context returns true and keeps TMUX/TMUX_PANE.
	liveSR := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{
				match: matchPrefix("display-message", "-p", "-t", "%7"),
				res:   ProcResult{Stdout: []byte(sock + "\t%7\t9876\t" + tty + "\n")},
			},
		},
	}
	ctx := newTestCtx(t, liveSR.fn, nil)
	env := map[string]string{
		"TMUX":      sock + ",9876,0",
		"TMUX_PANE": "%7",
		"OTHER":     "keep",
	}
	if !tmuxContextIsLive(ctx, env, tty) {
		t.Fatal("expected live tmux context")
	}
	if env["TMUX"] == "" || env["TMUX_PANE"] != "%7" {
		t.Fatalf("expected TMUX/TMUX_PANE kept when live, got %#v", env)
	}

	// Mismatched TTY drops TMUX and TMUX_PANE.
	staleEnv := map[string]string{
		"TMUX":      sock + ",9876,0",
		"TMUX_PANE": "%7",
		"OTHER":     "keep",
	}
	if tmuxContextIsLive(ctx, staleEnv, "/dev/ttys099") {
		t.Fatal("expected false on mismatched TTY")
	}
	if _, ok := staleEnv["TMUX"]; ok {
		t.Fatal("expected TMUX deleted when stale")
	}
	if _, ok := staleEnv["TMUX_PANE"]; ok {
		t.Fatal("expected TMUX_PANE deleted when stale")
	}
	if staleEnv["OTHER"] != "keep" {
		t.Fatal("expected unrelated env preserved")
	}

	// Unreachable tmux server drops TMUX and TMUX_PANE.
	deadSR := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{match: matchCmd("display-message"), res: ProcResult{ReturnCode: 1}},
		},
	}
	deadCtx := newTestCtx(t, deadSR.fn, nil)
	deadEnv := map[string]string{
		"TMUX":      sock + ",9876,0",
		"TMUX_PANE": "%7",
	}
	if tmuxContextIsLive(deadCtx, deadEnv, tty) {
		t.Fatal("expected false when tmux server fails")
	}
	if len(deadEnv) != 0 {
		t.Fatalf("expected TMUX and TMUX_PANE cleared, got %#v", deadEnv)
	}

	// ensureTmuxAnchor skips private socket, kicks default socket, and honors SIGHUP when running.
	origTicks := anchorWaitTicks
	origInterval := anchorWaitInterval
	origLaunchctl := launchctlRunFunc
	defer func() {
		anchorWaitTicks = origTicks
		anchorWaitInterval = origInterval
		launchctlRunFunc = origLaunchctl
	}()
	anchorWaitTicks = 2
	anchorWaitInterval = time.Millisecond

	var launchCalls [][]string
	launchctlRunFunc = func(argv []string) ProcResult {
		launchCalls = append(launchCalls, append([]string(nil), argv...))
		if len(argv) >= 2 && argv[1] == "list" {
			return ProcResult{ReturnCode: 0, Stdout: []byte("{\n  \"PID\" = 555;\n};\n")}
		}
		return ProcResult{ReturnCode: 0}
	}

	attempts := 0
	anchorCtx := newTestCtx(t, func(argv []string) ProcResult {
		attempts++
		if attempts == 1 {
			return ProcResult{ReturnCode: 1}
		}
		return ProcResult{ReturnCode: 0, Stdout: []byte("556\n")}
	}, nil)

	if warn := ensureTmuxAnchor(anchorCtx, anchorCtx.Env); warn != "" {
		t.Fatalf("expected empty warning after anchor recovery, got %q", warn)
	}
	if len(launchCalls) != 2 || launchCalls[1][1] != "kill" || launchCalls[1][2] != "SIGHUP" {
		t.Fatalf("expected launchctl list + kill SIGHUP, got %#v", launchCalls)
	}
}

func TestCmdShellExited(t *testing.T) {
	sr := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{match: matchPrefix("list-panes", "-s", "-t", "=shell"), res: ProcResult{Stdout: []byte("x\n")}},
			{
				match: matchPrefix("list-clients", "-t", "=shell"),
				res: ProcResult{Stdout: []byte(
					"/dev/ttys001" + unitSep + "code\n" +
						"/dev/ttys002" + unitSep + "code\n" +
						"/dev/ttys003" + unitSep + "other\n",
				)},
			},
			{
				match: matchPrefix("list-clients", "-F"),
				res: ProcResult{Stdout: []byte(
					"/dev/ttys001" + unitSep + "/dev/ttys001 101" + unitSep + "" + unitSep + "/dev/ttys002 102" + unitSep + "" + unitSep + "\n" +
						"/dev/ttys002" + unitSep + "/dev/ttys002 102" + unitSep + "" + unitSep + "/dev/ttys002 102" + unitSep + "" + unitSep + "\n",
				)},
			},
		},
	}
	ctx := newTestCtx(t, sr.fn, map[string]string{
		"TMUX": "/tmp/tmux-501/claude,123,0",
	})

	if rc := cmdShellExited(ctx); rc != 0 {
		t.Fatalf("expected rc=0, got %d", rc)
	}

	var switched []string
	for _, call := range sr.calls {
		for i := range call {
			if call[i] == "switch-client" && i+2 < len(call) {
				switched = append(switched, call[i+2])
			}
		}
		if len(call) < 3 || call[1] != "-S" || call[2] != "/tmp/tmux-501/claude" {
			t.Fatalf("expected socket path from $TMUX used, got %#v", call)
		}
	}
	if !reflect.DeepEqual(switched, []string{"/dev/ttys001"}) {
		t.Fatalf("expected only non-web-split code client switched, got %#v", switched)
	}

	// Multiple panes in =shell must not switch any clients.
	multiSR := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{match: matchPrefix("list-panes", "-s", "-t", "=shell"), res: ProcResult{Stdout: []byte("x\nx\n")}},
		},
	}
	multiCtx := newTestCtx(t, multiSR.fn, nil)
	if rc := cmdShellExited(multiCtx); rc != 0 {
		t.Fatalf("expected rc=0, got %d", rc)
	}
	if len(multiSR.calls) != 1 {
		t.Fatalf("expected early return when >1 pane, got %#v", multiSR.calls)
	}
}

func TestCmdShellAndEnterTmux(t *testing.T) {
	fakeTmux := filepath.Join(t.TempDir(), "tmux")
	if err := os.WriteFile(fakeTmux, []byte("#!/bin/sh\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	sr := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{match: matchPrefix("display-message", "-p", "#{pid}"), res: ProcResult{Stdout: []byte("999\n")}},
			{match: matchPrefix("has-session", "-t", "=shell"), res: ProcResult{ReturnCode: 0}},
			{match: matchPrefix("show-options"), res: ProcResult{Stdout: []byte("set\n")}},
		},
	}
	ctx := newTestCtx(t, sr.fn, map[string]string{
		"TMUX_CLIENT_FEATURES": "RGB",
	})
	ctx.Tmux.TmuxBin = fakeTmux

	var execBin string
	var execArgv []string
	captureExec := func(bin string, argv []string, envv []string) error {
		execBin = bin
		execArgv = append([]string(nil), argv...)
		return nil
	}

	cmdShell(ctx, webClientEnv{}, captureExec)
	if execBin != fakeTmux {
		t.Fatalf("expected exec of %s, got %q", fakeTmux, execBin)
	}
	wantShell := []string{fakeTmux, "-L", "claude", "-T", "RGB", "attach-session", "-t", "=shell"}
	if !reflect.DeepEqual(execArgv, wantShell) {
		t.Fatalf("cmdShell exec argv mismatch:\n got: %#v\nwant: %#v", execArgv, wantShell)
	}

	execBin, execArgv = "", nil
	ctx.TmuxConf = "/tmp/test-tmux.conf"
	cmdEnterTmux(ctx, webClientEnv{}, captureExec)
	wantEnter := []string{
		fakeTmux, "-L", "claude", "-T", "RGB", "-f", "/tmp/test-tmux.conf",
		"new-session", "-A", "-D", "-s", "code", "-n", "menu", "--", "/opt/bin/claude-select", "--launcher",
	}
	if !reflect.DeepEqual(execArgv, wantEnter) {
		t.Fatalf("cmdEnterTmux exec argv mismatch:\n got: %#v\nwant: %#v", execArgv, wantEnter)
	}
}

func TestCmdData(t *testing.T) {
	sr := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{
				match: matchPrefix("list-windows", "-t", "=code:"),
				res:   ProcResult{Stdout: []byte("1\tmy-proj\t/tmp/p\tsid-1\t0\t1\t\t\n")},
			},
		},
	}
	ctx := newTestCtx(t, sr.fn, nil)

	// Prepare tools file.
	toolsContent := "# comment\nhtop | Top Monitor | ~ | htop\nbad name | X | ~ | echo\n"
	if err := os.WriteFile(ctx.ToolsFile, []byte(toolsContent), 0o644); err != nil {
		t.Fatal(err)
	}

	// Prepare a recent Claude project transcript.
	projDir := filepath.Join(ctx.Home, "demo-proj")
	if err := os.MkdirAll(projDir, 0o755); err != nil {
		t.Fatal(err)
	}
	storeDir := filepath.Join(ctx.ClaudeDir, "projects", mangleProjectPath(projDir))
	if err := os.MkdirAll(storeDir, 0o755); err != nil {
		t.Fatal(err)
	}
	sid := "11111111-2222-3333-4444-555555555555"
	transcript := filepath.Join(storeDir, sid+".jsonl")
	line := `{"type":"user","cwd":` + jsonQuote(projDir) + `,"message":{"role":"user","content":"hello world"}}` + "\n"
	if err := os.WriteFile(transcript, []byte(line), 0o644); err != nil {
		t.Fatal(err)
	}

	var buf bytes.Buffer
	if rc := cmdDataTo(ctx, "recent", &buf); rc != 0 {
		t.Fatalf("recent rc=%d", rc)
	}
	recentFields := strings.Split(strings.TrimRight(buf.String(), "\n"), "\t")
	if len(recentFields) != 3 || recentFields[0] != projDir || recentFields[2] != sid {
		t.Fatalf("unexpected --data recent output: %q", buf.String())
	}

	buf.Reset()
	if rc := cmdDataTo(ctx, "tools", &buf); rc != 0 {
		t.Fatalf("tools rc=%d", rc)
	}
	toolLines := splitLines(buf.String())
	if len(toolLines) != 2 {
		t.Fatalf("expected 2 tool data lines (1 tool + 1 warning), got %#v", toolLines)
	}
	if !strings.HasPrefix(toolLines[0], "htop\tTop Monitor\t"+ctx.Home+"\thtop") {
		t.Fatalf("unexpected first tool line: %q", toolLines[0])
	}
	if !strings.HasPrefix(toolLines[1], "!\t") {
		t.Fatalf("expected warning line starting with !\\t, got %q", toolLines[1])
	}

	buf.Reset()
	if rc := cmdDataTo(ctx, "running", &buf); rc != 0 {
		t.Fatalf("running rc=%d", rc)
	}
	if !strings.Contains(buf.String(), "1\tmy-proj\t/tmp/p\tsid-1") {
		t.Fatalf("unexpected --data running output: %q", buf.String())
	}

	buf.Reset()
	if rc := cmdDataTo(ctx, "unknown", &buf); rc != 2 {
		t.Fatalf("expected rc=2 for unknown data kind, got %d", rc)
	}
}

func TestCmdListAndSessions(t *testing.T) {
	projDir := filepath.Join(t.TempDir(), "alpha-proj")
	subDir := filepath.Join(projDir, "nested")
	if err := os.MkdirAll(subDir, 0o755); err != nil {
		t.Fatal(err)
	}

	sidOpen := "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
	sidClosed := "11111111-2222-3333-4444-555555555555"

	sr := &scriptedRunner{
		t: t,
		steps: []fakeStep{
			{
				match: matchPrefix("list-windows", "-t", "=code:", "-F", "#{window_index}\t#{window_name}\t#{@proj}\t#{window_bell_flag}\t#{@launcher}\t#{@tool}"),
				res:   ProcResult{Stdout: []byte("1\talpha-win\t" + projDir + "\t0\t0\t\n2\tmenu\t\t0\t1\t\n")},
			},
			{
				match: matchPrefix("list-windows", "-t", "=code:", "-F", "#{window_index}\t#{@sid}\t#{@direct_sid}\t#{@tool}\t#{@proj}"),
				res:   ProcResult{Stdout: []byte("1\t" + sidOpen + "\t\t\t" + projDir + "\n")},
			},
		},
	}
	ctx := newTestCtx(t, sr.fn, nil)
	if err := os.WriteFile(ctx.ToolsFile, []byte("lazygit | LazyGit | ~ | lazygit\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	storeDir := filepath.Join(ctx.ClaudeDir, "projects", mangleProjectPath(projDir))
	if err := os.MkdirAll(storeDir, 0o755); err != nil {
		t.Fatal(err)
	}
	writeSess := func(sid, title string) {
		content := `{"type":"user","cwd":` + jsonQuote(projDir) + `,"message":{"role":"user","content":"hello"}}` + "\n" +
			`{"type":"custom-title","customTitle":` + jsonQuote(title) + `}` + "\n"
		if err := os.WriteFile(filepath.Join(storeDir, sid+".jsonl"), []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	writeSess(sidOpen, "Open Session Title")
	writeSess(sidClosed, "Closed Session Title")

	var listBuf bytes.Buffer
	if rc := cmdListTo(ctx, projDir, &listBuf); rc != 0 {
		t.Fatalf("cmdList rc=%d", rc)
	}
	listText := listBuf.String()
	for _, want := range []string{
		"WIN\t1\t",
		"SHELL\t\t",
		"TOOL\tlazygit\t",
		"DIRECT\tclaude\t",
		"RHERE\t" + projDir + "\t",
		"MKDIR\t" + projDir + "\t",
		"DIR\t" + subDir + "\t",
	} {
		if !strings.Contains(listText, want) {
			t.Fatalf("expected %q in --list output:\n%s", want, listText)
		}
	}
	if strings.Contains(listText, "WIN\t2\t") {
		t.Fatal("expected @launcher=1 window excluded from running rows")
	}

	var sessBuf bytes.Buffer
	if rc := cmdSessionsTo(ctx, projDir, &sessBuf); rc != 0 {
		t.Fatalf("cmdSessions rc=%d", rc)
	}
	sessText := sessBuf.String()
	for _, want := range []string{
		"NEW\t" + projDir + "\t",
		"BACK\t\t",
		"WIN\t1\t",
		"Open Session Title",
		"RESUMEID\t" + sidClosed + unitSep + projDir + "\t",
		"Closed Session Title",
	} {
		if !strings.Contains(sessText, want) {
			t.Fatalf("expected %q in --sessions output:\n%s", want, sessText)
		}
	}

	// Verify interactive prompts (mkdir + xrm DIR) without sleeping.
	var pOut bytes.Buffer
	noSleep := func(time.Duration) {}
	promptMkdirWith(projDir, strings.NewReader("created-sub\n"), &pOut, noSleep)
	createdPath := filepath.Join(projDir, "created-sub")
	if !isDir(createdPath) {
		t.Fatalf("expected directory created at %s, output=%q", createdPath, pOut.String())
	}

	pOut.Reset()
	promptXrmWith(ctx, "DIR", createdPath, strings.NewReader("y\n"), &pOut, noSleep)
	if isDir(createdPath) {
		t.Fatalf("expected directory removed at %s, output=%q", createdPath, pOut.String())
	}
}

func jsonQuote(s string) string {
	b, _ := json.Marshal(s)
	return string(b)
}
