// Tests for job_names.go and watch.go.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestPosixCksumMatchesSystemCksum(t *testing.T) {
	samples := []struct {
		name string
		data []byte
		want uint32
	}{
		{"empty", []byte(""), 4294967295},
		{"hello_nl", []byte("hello\n"), 3015617425},
		{"socket_path", []byte("/private/tmp/tmux-501/claude"), 3907952804},
		{"digits", []byte("123456789"), 930766865},
		{"default_sock", []byte("/tmp/tmux-501/default"), 3535378652},
		{"unicode_escaped", []byte("alpha-" + string([]rune{0x4e2d, 0x6587}) + "-omega"), 0},
		{"long_payload", bytes.Repeat([]byte("abc123XYZ"), 300), 0},
	}

	cksumBin := "/usr/bin/cksum"
	hasSystemCksum := isExecutableFile(cksumBin)

	for _, tc := range samples {
		t.Run(tc.name, func(t *testing.T) {
			got := posixCksum(tc.data)
			if tc.want != 0 && got != tc.want {
				t.Fatalf("posixCksum(%q) = %d, want %d", tc.data, got, tc.want)
			}
			if hasSystemCksum {
				cmd := exec.Command(cksumBin)
				cmd.Stdin = bytes.NewReader(tc.data)
				out, err := cmd.Output()
				if err != nil {
					t.Fatalf("running %s: %v", cksumBin, err)
				}
				fields := strings.Fields(string(out))
				if len(fields) < 1 {
					t.Fatalf("unexpected cksum output: %q", string(out))
				}
				wantSys, err := strconv.ParseUint(fields[0], 10, 32)
				if err != nil {
					t.Fatalf("parsing cksum output %q: %v", fields[0], err)
				}
				if got != uint32(wantSys) {
					t.Fatalf("posixCksum(%q) = %d, /usr/bin/cksum = %d", tc.data, got, wantSys)
				}
			}
		})
	}
}

func makeJobTestFixture(t *testing.T, claudeDir, jobID, sessionID, name, nameSource string, transcriptLines []string) (string, string) {
	t.Helper()
	jobDir := filepath.Join(claudeDir, "jobs", jobID)
	if err := os.MkdirAll(jobDir, 0o755); err != nil {
		t.Fatalf("mkdir job dir: %v", err)
	}
	stateContent := fmt.Sprintf("{\n  \"sessionId\": %q,\n  \"name\": %q,\n  \"nameSource\": %q,\n  \"nested\": {\n    \"count\": 1,\n    \"flag\": true\n  }\n}", sessionID, name, nameSource)
	statePath := filepath.Join(jobDir, "state.json")
	if err := os.WriteFile(statePath, []byte(stateContent), 0o600); err != nil {
		t.Fatalf("write state.json: %v", err)
	}

	projDir := filepath.Join(claudeDir, "projects", "-tmp-demo")
	if err := os.MkdirAll(projDir, 0o755); err != nil {
		t.Fatalf("mkdir projects dir: %v", err)
	}
	transcriptPath := filepath.Join(projDir, sessionID+".jsonl")
	var buf bytes.Buffer
	for _, line := range transcriptLines {
		buf.WriteString(line)
		buf.WriteByte('\n')
	}
	if err := os.WriteFile(transcriptPath, buf.Bytes(), 0o600); err != nil {
		t.Fatalf("write transcript: %v", err)
	}
	return statePath, transcriptPath
}

func TestJobNameFollowerRenameAndIncrementalOffset(t *testing.T) {
	tmp := t.TempDir()
	claudeDir := filepath.Join(tmp, "claude")
	stateDir := filepath.Join(tmp, "state")
	memPath := defaultJobNamesStatePath(stateDir)

	sid := "11111111-2222-3333-4444-555555555555"
	firstTitle := "Refactor Core " + string([]rune{0x4e2d, 0x6587}) + " <tag>"
	secondTitle := "Ship Native Binary"

	statePath, transcriptPath := makeJobTestFixture(t, claudeDir, "11111111", sid, "Initial Auto", "auto", []string{
		`{"type":"user","cwd":"/tmp/demo"}`,
		fmt.Sprintf(`{"type":"agent-name","sessionId":"%s","agentName":"%s"}`, sid, firstTitle),
		`{"type":"agent-name","sessionId":"aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee","agentName":"Other Session"}`,
	})

	if rc := runJobNameFollower(claudeDir, memPath, false); rc != 0 {
		t.Fatalf("runJobNameFollower returned %d, want 0", rc)
	}

	rawAfter, err := os.ReadFile(statePath)
	if err != nil {
		t.Fatalf("read state.json: %v", err)
	}
	wantAfter := fmt.Sprintf("{\n  \"sessionId\": %q,\n  \"name\": %q,\n  \"nameSource\": \"auto\",\n  \"nested\": {\n    \"count\": 1,\n    \"flag\": true\n  }\n}", sid, firstTitle)
	if string(rawAfter) != wantAfter {
		t.Fatalf("state.json mismatch:\ngot:\n%s\nwant:\n%s", string(rawAfter), wantAfter)
	}

	mem1 := loadJobMemory(memPath)
	if mem1.SchemaV != jobNameSchemaVersion {
		t.Fatalf("schema_v = %d, want %d", mem1.SchemaV, jobNameSchemaVersion)
	}
	rec1 := mem1.Jobs["11111111"]
	if rec1 == nil || rec1.Offset == nil || *rec1.Offset <= 0 {
		t.Fatalf("expected positive saved offset, got %+v", rec1)
	}
	offsetAfterFirst := *rec1.Offset

	// Append a second agent-name record and ensure incremental scan picks it up.
	f, err := os.OpenFile(transcriptPath, os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		t.Fatalf("open transcript for append: %v", err)
	}
	if _, err := fmt.Fprintf(f, "{\"type\":\"agent-name\",\"sessionId\":%q,\"agentName\":%q}\n", sid, secondTitle); err != nil {
		_ = f.Close()
		t.Fatalf("append transcript: %v", err)
	}
	_ = f.Close()

	if rc := runJobNameFollower(claudeDir, memPath, false); rc != 0 {
		t.Fatalf("second runJobNameFollower returned %d, want 0", rc)
	}
	rawSecond, err := os.ReadFile(statePath)
	if err != nil {
		t.Fatalf("read updated state.json: %v", err)
	}
	if !strings.Contains(string(rawSecond), fmt.Sprintf(`"name": %q`, secondTitle)) {
		t.Fatalf("expected second title %q in state.json, got:\n%s", secondTitle, string(rawSecond))
	}

	mem2 := loadJobMemory(memPath)
	rec2 := mem2.Jobs["11111111"]
	if rec2 == nil || rec2.Offset == nil || *rec2.Offset <= offsetAfterFirst {
		t.Fatalf("expected offset to advance beyond %d, got %+v", offsetAfterFirst, rec2)
	}
	if len(rec2.Names) != 2 || rec2.Names[0] != firstTitle || rec2.Names[1] != secondTitle {
		t.Fatalf("unexpected names slice: %#v", rec2.Names)
	}

	logBytes, err := os.ReadFile(filepath.Join(stateDir, "job-names.log"))
	if err != nil {
		t.Fatalf("read job-names.log: %v", err)
	}
	lines := splitLines(string(logBytes))
	if len(lines) != 2 {
		t.Fatalf("expected 2 log events, got %d: %q", len(lines), string(logBytes))
	}
	var ev map[string]any
	if err := json.Unmarshal([]byte(lines[1]), &ev); err != nil {
		t.Fatalf("unmarshal log line: %v", err)
	}
	if ev["event"] != "renamed" || ev["name"] != secondTitle || ev["was"] != firstTitle {
		t.Fatalf("unexpected log event: %#v", ev)
	}
}

func TestJobNameFollowerSkipsNonAutoAndSymlinks(t *testing.T) {
	tmp := t.TempDir()
	claudeDir := filepath.Join(tmp, "claude")
	stateDir := filepath.Join(tmp, "state")
	memPath := defaultJobNamesStatePath(stateDir)

	sidUser := "22222222-2222-3333-4444-555555555555"
	userStatePath, _ := makeJobTestFixture(t, claudeDir, "22222222", sidUser, "Pinned User Title", "user", []string{
		fmt.Sprintf(`{"type":"agent-name","sessionId":"%s","agentName":"Auto Should Not Win"}`, sidUser),
	})
	origUserBytes, err := os.ReadFile(userStatePath)
	if err != nil {
		t.Fatalf("read user state: %v", err)
	}

	// Create a symlinked state.json job that must be skipped.
	sidLink := "33333333-2222-3333-4444-555555555555"
	targetFile := filepath.Join(tmp, "external-state.json")
	origTarget := fmt.Sprintf("{\n  \"sessionId\": %q,\n  \"name\": \"External Original\",\n  \"nameSource\": \"auto\"\n}", sidLink)
	if err := os.WriteFile(targetFile, []byte(origTarget), 0o600); err != nil {
		t.Fatalf("write external state: %v", err)
	}
	linkJobDir := filepath.Join(claudeDir, "jobs", "33333333")
	if err := os.MkdirAll(linkJobDir, 0o755); err != nil {
		t.Fatalf("mkdir link job dir: %v", err)
	}
	if err := os.Symlink(targetFile, filepath.Join(linkJobDir, "state.json")); err != nil {
		t.Fatalf("create symlink: %v", err)
	}
	projDir := filepath.Join(claudeDir, "projects", "-tmp-demo")
	if err := os.WriteFile(filepath.Join(projDir, sidLink+".jsonl"),
		[]byte(fmt.Sprintf("{\"type\":\"agent-name\",\"sessionId\":%q,\"agentName\":\"Should Never Write\"}\n", sidLink)), 0o600); err != nil {
		t.Fatalf("write link transcript: %v", err)
	}

	if rc := runJobNameFollower(claudeDir, memPath, false); rc != 0 {
		t.Fatalf("runJobNameFollower returned %d, want 0", rc)
	}

	afterUserBytes, _ := os.ReadFile(userStatePath)
	if !bytes.Equal(afterUserBytes, origUserBytes) {
		t.Fatalf("non-auto state.json was modified:\n%s", string(afterUserBytes))
	}
	afterTargetBytes, _ := os.ReadFile(targetFile)
	if string(afterTargetBytes) != origTarget {
		t.Fatalf("symlink target was modified:\n%s", string(afterTargetBytes))
	}
}

func TestJobNameFollowerMaxWritesGivesUpOnce(t *testing.T) {
	tmp := t.TempDir()
	claudeDir := filepath.Join(tmp, "claude")
	stateDir := filepath.Join(tmp, "state")
	memPath := defaultJobNamesStatePath(stateDir)

	sid := "44444444-2222-3333-4444-555555555555"
	statePath, _ := makeJobTestFixture(t, claudeDir, "44444444", sid, "Old Name", "auto", []string{
		fmt.Sprintf(`{"type":"agent-name","sessionId":"%s","agentName":"Target Name"}`, sid),
	})
	origBytes, err := os.ReadFile(statePath)
	if err != nil {
		t.Fatalf("read orig state: %v", err)
	}

	// Simulate external reverts after each of the 3 allowed writes, then 2 extra rounds.
	for round := 0; round < 5; round++ {
		if rc := runJobNameFollower(claudeDir, memPath, false); rc != 0 {
			t.Fatalf("round %d returned %d", round, rc)
		}
		if round < 3 {
			// Revert file to Old Name as if Claude Code overwrote it back.
			if err := os.WriteFile(statePath, origBytes, 0o600); err != nil {
				t.Fatalf("revert state.json on round %d: %v", round, err)
			}
		}
	}

	// After giving up, file must stay untouched as Old Name.
	finalBytes, _ := os.ReadFile(statePath)
	if !bytes.Equal(finalBytes, origBytes) {
		t.Fatalf("expected follower to stop modifying after MAX_WRITES, got:\n%s", string(finalBytes))
	}

	logBytes, err := os.ReadFile(filepath.Join(stateDir, "job-names.log"))
	if err != nil {
		t.Fatalf("read job-names.log: %v", err)
	}
	var renamedCount, gaveUpCount int
	for _, line := range splitLines(string(logBytes)) {
		var ev map[string]any
		if err := json.Unmarshal([]byte(line), &ev); err != nil {
			t.Fatalf("unmarshal event: %v", err)
		}
		switch ev["event"] {
		case "renamed":
			renamedCount++
		case "gave_up":
			gaveUpCount++
		}
	}
	if renamedCount != 3 || gaveUpCount != 1 {
		t.Fatalf("got renamed=%d gave_up=%d, want renamed=3 gave_up=1", renamedCount, gaveUpCount)
	}
}

func TestJobNameFollowerCASDigestGuard(t *testing.T) {
	tmp := t.TempDir()
	path := filepath.Join(tmp, "state.json")
	raw := []byte("{\n  \"sessionId\": \"55555555-2222-3333-4444-555555555555\",\n  \"name\": \"Before\",\n  \"nameSource\": \"auto\"\n}")
	if err := os.WriteFile(path, raw, 0o600); err != nil {
		t.Fatalf("write initial state: %v", err)
	}
	state, err := parseOrderedJSONObject(raw)
	if err != nil {
		t.Fatalf("parse ordered json: %v", err)
	}

	// Modify file concurrently before renameJobStateFile attempts its locked CAS write.
	concurrent := []byte("{\n  \"sessionId\": \"55555555-2222-3333-4444-555555555555\",\n  \"name\": \"Concurrent Writer\",\n  \"nameSource\": \"user\"\n}")
	if err := os.WriteFile(path, concurrent, 0o600); err != nil {
		t.Fatalf("simulate concurrent write: %v", err)
	}

	written, err := renameJobStateFile(path, raw, state, "Stale Follower Name")
	if err != nil {
		t.Fatalf("expected nil error on digest mismatch, got %v", err)
	}
	if written {
		t.Fatalf("expected written=false when on-disk digest changed")
	}
	got, _ := os.ReadFile(path)
	if !bytes.Equal(got, concurrent) {
		t.Fatalf("concurrent write was clobbered:\n%s", string(got))
	}
}

func newTestWatchContext(t *testing.T, serverPID, socketName, socketPath string) *SelectContext {
	t.Helper()
	tmp := t.TempDir()
	runner := func(argv []string) ProcResult {
		joined := strings.Join(argv, " ")
		if strings.Contains(joined, "#{pid}") {
			return ProcResult{ReturnCode: 0, Stdout: []byte(serverPID + "\n")}
		}
		if strings.Contains(joined, "#{socket_path}") {
			return ProcResult{ReturnCode: 0, Stdout: []byte(socketPath + "\n")}
		}
		if strings.Contains(joined, "list-windows") {
			return ProcResult{ReturnCode: 0, Stdout: nil}
		}
		return ProcResult{ReturnCode: 0}
	}
	tm, err := NewSelectTmux("tmux", socketName, socketPath, runner)
	if err != nil {
		t.Fatalf("NewSelectTmux: %v", err)
	}
	return &SelectContext{
		Tmux:      tm,
		ClaudeDir: filepath.Join(tmp, "claude"),
		StateDir:  filepath.Join(tmp, "state"),
		Session:   codeSession,
		Env:       map[string]string{},
	}
}

func TestWatchLockContentionStaleTakeoverAndGracefulStop(t *testing.T) {
	root := t.TempDir()
	selfPID := strconv.Itoa(os.Getpid())
	ctx := newTestWatchContext(t, selfPID, "testwatch", "")
	lockDir := watchLockDir(root, selfPID, "testwatch", "")

	// 1. Live watcher acquires lock, ticks, and cleans up on context cancel.
	runCtx, cancel := context.WithCancel(context.Background())
	var ticks atomic.Int32
	ticked := make(chan struct{}, 1)
	done := make(chan int, 1)

	go func() {
		rc := runWatchWithContext(runCtx, ctx, selfPID, root, 25*time.Millisecond, func() {
			if ticks.Add(1) == 1 {
				select {
				case ticked <- struct{}{}:
				default:
				}
			}
		})
		done <- rc
	}()

	select {
	case <-ticked:
	case <-time.After(2 * time.Second):
		cancel()
		t.Fatal("timed out waiting for first watcher tick")
	}

	if !serverWatcherAlive(ctx, root) {
		cancel()
		t.Fatal("expected serverWatcherAlive to report true while watcher holds lock")
	}
	if owner := watchLockOwner(lockDir); owner != selfPID {
		cancel()
		t.Fatalf("lock owner = %q, want %q", owner, selfPID)
	}

	// 2. Second watcher invocation while lock is held by live owner exits 0 immediately without ticking.
	var secondTicks atomic.Int32
	rc2 := runWatchWithContext(context.Background(), ctx, selfPID, root, 25*time.Millisecond, func() {
		secondTicks.Add(1)
	})
	if rc2 != 0 {
		cancel()
		t.Fatalf("second watcher returned %d, want 0", rc2)
	}
	if secondTicks.Load() != 0 {
		cancel()
		t.Fatalf("second watcher should not have ticked while lock was held, got %d", secondTicks.Load())
	}

	// 3. Cancel first watcher -> exits 0 cleanly and removes lockdir.
	cancel()
	select {
	case rc := <-done:
		if rc != 0 {
			t.Fatalf("first watcher returned %d, want 0", rc)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("timed out waiting for watcher graceful exit")
	}
	if _, err := os.Stat(lockDir); !os.IsNotExist(err) {
		t.Fatalf("expected lockdir %s to be removed on exit, err=%v", lockDir, err)
	}

	// 4. Stale lockdir owned by a dead PID is reclaimed cleanly.
	if err := os.Mkdir(lockDir, 0o700); err != nil {
		t.Fatalf("mkdir stale lockdir: %v", err)
	}
	if err := os.WriteFile(filepath.Join(lockDir, "pid"), []byte("99999999\n"), 0o600); err != nil {
		t.Fatalf("write stale pid: %v", err)
	}
	if serverWatcherAlive(ctx, root) {
		t.Fatal("stale dead-PID lock must not be reported alive")
	}

	runCtx3, cancel3 := context.WithCancel(context.Background())
	reclaimed := make(chan struct{}, 1)
	done3 := make(chan int, 1)
	go func() {
		done3 <- runWatchWithContext(runCtx3, ctx, selfPID, root, 25*time.Millisecond, func() {
			select {
			case reclaimed <- struct{}{}:
			default:
			}
		})
	}()

	select {
	case <-reclaimed:
	case <-time.After(2 * time.Second):
		cancel3()
		t.Fatal("timed out waiting for stale lock takeover")
	}
	if owner := watchLockOwner(lockDir); owner != selfPID {
		cancel3()
		t.Fatalf("after takeover lock owner = %q, want %q", owner, selfPID)
	}
	cancel3()
	if rc3 := <-done3; rc3 != 0 {
		t.Fatalf("takeover watcher returned %d, want 0", rc3)
	}
	if _, err := os.Stat(lockDir); !os.IsNotExist(err) {
		t.Fatalf("expected reclaimed lockdir to be cleaned up, err=%v", err)
	}
}

func TestWatchServerWatcherAliveChecksSocketPathAndName(t *testing.T) {
	root := t.TempDir()
	selfPID := strconv.Itoa(os.Getpid())
	sockPath := "/private/tmp/tmux-501/claude"
	ctx := newTestWatchContext(t, selfPID, "claude", sockPath)

	pathLock := watchLockDir(root, selfPID, "claude", sockPath)
	if !strings.Contains(filepath.Base(pathLock), "3907952804") {
		t.Fatalf("expected posix cksum 3907952804 in lockdir name, got %s", pathLock)
	}
	if err := os.Mkdir(pathLock, 0o700); err != nil {
		t.Fatalf("mkdir pathLock: %v", err)
	}
	if err := os.WriteFile(filepath.Join(pathLock, "pid"), []byte(selfPID+"\n"), 0o600); err != nil {
		t.Fatalf("write pid: %v", err)
	}
	if !serverWatcherAlive(ctx, root) {
		t.Fatal("expected serverWatcherAlive true when socketPath lock is live")
	}
	_ = os.RemoveAll(pathLock)

	nameLock := watchLockDir(root, selfPID, "claude", "")
	if err := os.Mkdir(nameLock, 0o700); err != nil {
		t.Fatalf("mkdir nameLock: %v", err)
	}
	if err := os.WriteFile(filepath.Join(nameLock, "pid"), []byte(selfPID+"\n"), 0o600); err != nil {
		t.Fatalf("write pid: %v", err)
	}
	if !serverWatcherAlive(ctx, root) {
		t.Fatal("expected serverWatcherAlive true when socketName fallback lock is live")
	}
}
