package main

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

func writeProgram(t *testing.T, path, content string) string {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(content), 0o555); err != nil {
		t.Fatal(err)
	}
	return path
}

func mustPin(t *testing.T, source, root string) (string, *os.File) {
	t.Helper()
	path, lock, err := pinExecutable(source, root)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = lock.Close() })
	return path, lock
}

func TestPinExecutableCopiesOnceAndPrivately(t *testing.T) {
	dir := t.TempDir()
	source, root := writeProgram(t, filepath.Join(dir, "Cellar/p/1/bin/claude-select"), "one"), filepath.Join(dir, "versions")
	path, _ := mustPin(t, source, root)
	if got, err := os.ReadFile(path); err != nil || string(got) != "one" || filepath.Base(path) != "claude-select" {
		t.Fatalf("copy %s = %q, %v", path, got, err)
	}
	for p, want := range map[string]os.FileMode{path: 0o700, filepath.Dir(path): 0o700, root: 0o700} {
		if info, err := os.Stat(p); err != nil || info.Mode().Perm() != want {
			t.Errorf("%s: mode %v, want %v (%v)", p, info.Mode().Perm(), want, err)
		}
	}
	first, _ := os.Stat(path)
	again, _ := mustPin(t, source, root)
	second, _ := os.Stat(again)
	if again != path || !os.SameFile(first, second) {
		t.Fatal("the same program has to reuse its copy: a running process would lose its file")
	}
	if left, _ := filepath.Glob(filepath.Join(filepath.Dir(path), ".tmp-*")); len(left) != 0 {
		t.Fatalf("left behind: %v", left)
	}
}

func TestPinExecutableCopiesBytesWhereCloningFails(t *testing.T) {
	dir := t.TempDir()
	defer func(old func(string, string) error) { cloneFileFn = old }(cloneFileFn)
	cloneFileFn = func(_, target string) error { // A failed clone may leave a partial file.
		_ = os.WriteFile(target, []byte("par"), 0o600)
		return syscall.ENOTSUP
	}
	path, _ := mustPin(t, writeProgram(t, filepath.Join(dir, "a"), "whole program"), filepath.Join(dir, "v"))
	if got, _ := os.ReadFile(path); string(got) != "whole program" {
		t.Fatalf("copy = %q", got)
	}
}

func TestPinExecutableRefusesAProgramReplacedMidway(t *testing.T) {
	dir := t.TempDir()
	defer func(old func(string, string) error) { cloneFileFn = old }(cloneFileFn)
	cloneFileFn = func(_, target string) error { return os.WriteFile(target, []byte("other"), 0o755) }
	root := filepath.Join(dir, "v")
	if path, _, err := pinExecutable(writeProgram(t, filepath.Join(dir, "a"), "first"), root); err == nil {
		t.Fatalf("accepted %s under the digest of another program", path)
	}
	if left, _ := filepath.Glob(filepath.Join(root, "*", "*")); len(left) != 0 {
		t.Fatalf("left behind: %v", left)
	}
}

func TestPruneKeepsCopiesInUse(t *testing.T) {
	dir := t.TempDir()
	root := filepath.Join(dir, "v")
	oldPath, oldLock := mustPin(t, writeProgram(t, filepath.Join(dir, "a"), "old"), root)
	newer, _ := mustPin(t, writeProgram(t, filepath.Join(dir, "b"), "new"), root)
	if _, err := os.Stat(oldPath); err != nil {
		t.Fatalf("removed a copy that is in use: %v", err)
	}
	stale, fresh := filepath.Join(filepath.Dir(newer), ".tmp-1"), filepath.Join(filepath.Dir(newer), ".tmp-2")
	for _, p := range []string{stale, fresh} {
		_ = os.WriteFile(p, nil, 0o600)
	}
	_ = os.Chtimes(stale, time.Now(), time.Now().Add(-2*time.Hour))
	_ = oldLock.Close()
	mustPin(t, filepath.Join(dir, "b"), root)
	if _, err := os.Stat(filepath.Dir(oldPath)); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("an unused copy stays: %v", err)
	}
	if _, err := os.Stat(newer); err != nil {
		t.Errorf("removed its own copy: %v", err)
	}
	if _, err := os.Stat(stale); !errors.Is(err, os.ErrNotExist) {
		t.Error("an abandoned partial copy stays")
	}
	if _, err := os.Stat(fresh); err != nil {
		t.Error("removed a partial copy that may still be written")
	}
}

func TestPinExecutableGivesUpOnABusyGate(t *testing.T) {
	dir := t.TempDir()
	defer func(old time.Duration) { pinGateWait = old }(pinGateWait)
	pinGateWait = 20 * time.Millisecond
	root := filepath.Join(dir, "v")
	gate, err := openGate(root)
	if err != nil {
		t.Fatal(err)
	}
	defer gate.Close()
	if _, _, err := pinExecutable(writeProgram(t, filepath.Join(dir, "a"), "x"), root); err == nil {
		t.Fatal("went on while another process changes the copies")
	}
}

func TestKeepExecutableOnlyForLastingModes(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	calls := 0
	count := func(string, []string, []string) error { calls++; return errors.New("not in a test") }
	// The test binary is not in a Cellar, so nothing may be pinned whatever the mode.
	for _, argv := range [][]string{{"claude-select"}, {"claude-select", "--list"}, {"claude-select", "--launcher"}} {
		keepExecutable(argv, nil, count)
	}
	if calls != 0 {
		t.Fatalf("exec called %d times", calls)
	}
	for _, mode := range []string{"--launcher", "--menu", "--switch", "--watch", "--enter", "--enter-direct"} {
		if !lastingModes[mode] {
			t.Errorf("%s stays open", mode)
		}
	}
	for _, mode := range []string{"--popup", "--list", "--data", "--action", "--sync", "--shell", "--tmux", "--version"} {
		if lastingModes[mode] {
			t.Errorf("%s ends by itself or becomes tmux", mode)
		}
	}
}

func TestAdoptPinnedHidesItselfAndKeepsTheStartPath(t *testing.T) {
	defer func() { launchedAs = "" }()
	file := writeProgram(t, filepath.Join(t.TempDir(), "bin", "claude-select"), "x")
	for value, want := range map[string]string{"999999:" + file: file, "garbage": "", "3:relative": ""} {
		launchedAs = ""
		t.Setenv(pinnedEnv, value)
		if !adoptPinned() {
			t.Errorf("%q: has to count as pinned, or the exec repeats for ever", value)
		}
		if _, there := os.LookupEnv(pinnedEnv); there {
			t.Errorf("%q: leaks to child processes", value)
		}
		if launchedAs != want {
			t.Errorf("%q: start path %q, want %q", value, launchedAs, want)
		}
	}
	launchedAs = file
	if got := resolveSelfArgv(map[string]string{}, t.TempDir()); len(got) != 1 || got[0] != file {
		t.Errorf("new windows start from %v, want %s", got, file)
	}
	if got := resolveSelfArgv(map[string]string{"CLAUDE_SELECT_SELF": "/x/y"}, t.TempDir()); got[0] != "/x/y" {
		t.Errorf("explicit setting lost: %v", got)
	}
	t.Setenv("PATH", filepath.Dir(file))
	launchedAs = "/gone/claude-select"
	if got := resolveSelfArgv(map[string]string{}, t.TempDir()); got[0] != file {
		t.Errorf("after the start path went away: %v", got)
	}
}

// runningFile is the path of the file a process executes, as the system reports it.
func runningFile(t *testing.T, pid int) string {
	t.Helper()
	if runtime.GOOS == "linux" {
		path, _ := os.Readlink("/proc/" + strconv.Itoa(pid) + "/exe")
		return path
	}
	out, _ := exec.Command("/usr/sbin/lsof", "-a", "-p", strconv.Itoa(pid), "-d", "txt", "-Fn").Output()
	for _, line := range strings.Split(string(out), "\n") {
		if strings.HasPrefix(line, "n") {
			return line[1:]
		}
	}
	return ""
}

func buildSelect(t *testing.T, dest, buildID string) string {
	t.Helper()
	goBin, err := exec.LookPath("go")
	if err != nil {
		t.Skip("go is not on PATH")
	}
	cmd := exec.Command(goBin, "build", "-trimpath", "-ldflags=-s -w -buildid="+buildID, "-o", dest, ".")
	cmd.Env = append(os.Environ(), "CGO_ENABLED=0")
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("build: %v\n%s", err, out)
	}
	return dest
}

func TestARunningProgramKeepsItsFileAcrossAnUpgrade(t *testing.T) {
	if testing.Short() {
		t.Skip("builds and starts the program")
	}
	// Short path: a tmux socket name may not exceed about 100 bytes.
	dir, err := os.MkdirTemp("/tmp", "cs-pin-")
	if err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(dir)
	if dir, err = filepath.EvalSymlinks(dir); err != nil {
		t.Fatal(err)
	}
	home := filepath.Join(dir, "h")
	link := filepath.Join(dir, "bin", "claude-select")
	for _, d := range []string{home, filepath.Dir(link), filepath.Join(dir, "rt")} {
		if err := os.MkdirAll(d, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	install := func(version string) {
		t.Helper()
		program := buildSelect(t, filepath.Join(dir, "Cellar", "p", version, "bin", "claude-select"), version)
		_ = os.Remove(link)
		if err := os.Symlink(program, link); err != nil {
			t.Fatal(err)
		}
	}
	// A watcher of this test process: it stays until told to stop and never needs a terminal.
	start := func(runtimeDir string) *exec.Cmd {
		t.Helper()
		if err := os.MkdirAll(runtimeDir, 0o700); err != nil {
			t.Fatal(err)
		}
		cmd := exec.Command(link, "--watch", strconv.Itoa(os.Getpid()))
		cmd.Env = []string{
			"HOME=" + home, "PATH=/usr/bin:/bin", "MACTRL_STATE_DIR=" + filepath.Join(dir, "state"),
			"CLAUDE_SELECT_SOCKET_PATH=" + filepath.Join(dir, "s"),
			"TMUX_TMPDIR=" + dir, "CLAUDE_SELECT_RUNTIME_DIR=" + runtimeDir,
		}
		if err := cmd.Start(); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = cmd.Process.Kill(); _, _ = cmd.Process.Wait() })
		deadline := time.Now().Add(10 * time.Second)
		for {
			if locks, _ := filepath.Glob(filepath.Join(runtimeDir, "cs-watch-*", "pid")); len(locks) == 1 {
				return cmd
			}
			if time.Now().After(deadline) {
				t.Fatal("the watcher did not start")
			}
			time.Sleep(20 * time.Millisecond)
		}
	}
	stop := func(cmd *exec.Cmd) {
		t.Helper()
		_ = cmd.Process.Signal(syscall.SIGTERM)
		_, _ = cmd.Process.Wait()
	}

	install("1")
	old := start(filepath.Join(dir, "rt", "a"))
	running := runningFile(t, old.Process.Pid)
	if !strings.HasPrefix(running, filepath.Join(dir, "state", "claude-select", "versions")+"/") {
		t.Fatalf("runs from %q", running)
	}
	if out, _ := exec.Command("/bin/ps", "-wwo", "command=", "-p", strconv.Itoa(old.Process.Pid)).Output(); !strings.HasPrefix(string(out), link+" --watch ") {
		t.Errorf("command line changed: %q", out)
	}
	// The upgrade: a new version appears and the old one is deleted.
	install("2")
	if err := os.RemoveAll(filepath.Join(dir, "Cellar", "p", "1")); err != nil {
		t.Fatal(err)
	}
	second := start(filepath.Join(dir, "rt", "b"))
	newRunning := runningFile(t, second.Process.Pid)
	if newRunning == running || newRunning == "" {
		t.Fatalf("after the upgrade a new start runs %q", newRunning)
	}
	if got := runningFile(t, old.Process.Pid); got != running {
		t.Errorf("the old process reports %q, want %q", got, running)
	}
	if _, err := os.Stat(running); err != nil {
		t.Fatalf("the running program lost its file: %v", err)
	}
	stop(old)
	third := start(filepath.Join(dir, "rt", "c"))
	if _, err := os.Stat(running); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("the unused copy stays: %v", err)
	}
	if _, err := os.Stat(newRunning); err != nil {
		t.Errorf("removed a copy in use: %v", err)
	}
	stop(second)
	stop(third)
}

func TestShortCommandsAreNotCopied(t *testing.T) {
	if testing.Short() {
		t.Skip("builds and starts the program")
	}
	dir := t.TempDir()
	program := buildSelect(t, filepath.Join(dir, "Cellar", "p", "1", "bin", "claude-select"), "1")
	state := filepath.Join(dir, "state")
	for _, mode := range []string{"--version", "--help"} {
		cmd := exec.Command(program, mode)
		cmd.Env = []string{"HOME=" + dir, "MACTRL_STATE_DIR=" + state}
		if out, err := cmd.Output(); err != nil || len(out) == 0 {
			t.Fatalf("%s: %q, %v", mode, out, err)
		}
	}
	if _, err := os.Stat(state); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("a command that ends at once made a copy: %v", err)
	}
}

func TestStartsFromTheCellarWhenNoCopyCanBeMade(t *testing.T) {
	if testing.Short() {
		t.Skip("builds and starts the program")
	}
	dir := t.TempDir()
	program := buildSelect(t, filepath.Join(dir, "Cellar", "p", "1", "bin", "claude-select"), "1")
	state := filepath.Join(dir, "state")
	if err := os.WriteFile(state, nil, 0o600); err != nil { // A file where the folder should be.
		t.Fatal(err)
	}
	cmd := exec.Command(program, "--enter", dir, "bogus")
	cmd.Env = []string{"HOME=" + dir, "PATH=/usr/bin:/bin", "MACTRL_STATE_DIR=" + state, "TMUX_TMPDIR=" + dir, "CLAUDE_SELECT_TMUX_SOCK=cs-pin-test"}
	out, _ := cmd.CombinedOutput()
	if !strings.Contains(string(out), "bogus") {
		t.Fatalf("the command did not run: %q", out)
	}
}
