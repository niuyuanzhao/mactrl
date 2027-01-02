// Keep the executable of a long-running claude-select on disk while Homebrew upgrades the formula.
//
// An upgrade deletes the Cellar file that open menus and session windows still execute. macOS then
// cannot tell who such a process is, and its first read of a protected folder gets that folder refused
// for everything under the same tmux host. A mode that stays open therefore continues, with the same
// PID, arguments and environment, in a private copy under the state directory. Each process holds a
// shared lock on its copy, so a copy nobody runs any more can be told apart and removed.
package main

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unsafe"
)

const (
	// pinnedEnv hands "<lock fd>:<path the user's command named>" to the copy; it never reaches a child.
	pinnedEnv       = "CLAUDE_SELECT_PINNED"
	pinnedName      = "claude-select"
	pinGateName     = ".lock"
	pinGateDelay    = 5 * time.Millisecond
	pinLeftoverAge  = time.Hour
	sysClonefile    = 462 // clonefile(2) on macOS
	pinTempPrefix   = ".tmp-"
	pinDigestLength = 32
)

// lastingModes stay open: on the screen, in the background, or waiting for a line of input.
var lastingModes = map[string]bool{
	"--launcher": true, "--menu": true, "--switch": true, "--watch": true,
	"--enter": true, "--enter-direct": true, "--finish-window-exit": true,
	"--mkdir": true, "--xrm": true,
}

// pinGateWait bounds how long a start waits for another one that is making or removing copies.
var pinGateWait = time.Second

// launchedAs is the path this command was started by when it now runs from a pinned copy. New windows
// must start from there, or they would keep using an old version after an upgrade.
var launchedAs string

func pinRoot(stateDir string) string {
	return filepath.Join(stateDir, "claude-select", "versions")
}

func inCellar(path string) bool {
	return strings.Contains(path, "/Cellar/")
}

// keepExecutable continues a lasting mode in a pinned copy. It returns when this process already runs
// from one, does not need one, or could not get one: the command then goes on from the current file.
func keepExecutable(argv []string, environ []string, execFn ExecFunc) {
	if len(argv) < 2 || adoptPinned() || !lastingModes[argv[1]] {
		return
	}
	exe, err := os.Executable()
	if err != nil {
		return
	}
	source, err := filepath.EvalSymlinks(exe)
	if err != nil || !inCellar(source) {
		return
	}
	env := envMapFromEnviron()
	home := strings.TrimSpace(env["HOME"])
	if home == "" {
		return
	}
	pinned, lock, err := pinExecutable(source, pinRoot(resolveStateDir(env, home)))
	if err != nil {
		return
	}
	defer lock.Close()
	// The lock has to survive exec: without it the copy looks unused until the new image takes its own.
	if err := setCloseOnExec(lock.Fd(), false); err != nil {
		return
	}
	handover := fmt.Sprintf("%s=%d:%s", pinnedEnv, lock.Fd(), exe)
	_ = execFn(pinned, argv, append(append([]string{}, environ...), handover))
	runtime.KeepAlive(lock)
}

// adoptPinned takes over what keepExecutable handed across exec and reports whether it did.
func adoptPinned() bool {
	value, found := os.LookupEnv(pinnedEnv)
	if !found {
		return false
	}
	_ = os.Unsetenv(pinnedEnv)
	number, path, ok := strings.Cut(value, ":")
	if !ok || !filepath.IsAbs(path) {
		return true
	}
	launchedAs = path
	if fd, err := strconv.Atoi(number); err == nil && fd > 2 {
		// Held until this process ends or becomes another program; never closed on purpose.
		_ = setCloseOnExec(uintptr(fd), true)
	}
	return true
}

func setCloseOnExec(fd uintptr, on bool) error {
	flag := uintptr(0)
	if on {
		flag = syscall.FD_CLOEXEC
	}
	if _, _, errno := syscall.Syscall(syscall.SYS_FCNTL, fd, syscall.F_SETFD, flag); errno != 0 {
		return errno
	}
	return nil
}

// pinExecutable returns the copy of source under root, made when missing, with a shared lock held on it.
func pinExecutable(source, root string) (string, *os.File, error) {
	in, err := os.Open(source)
	if err != nil {
		return "", nil, err
	}
	defer in.Close()
	info, err := in.Stat()
	if err != nil {
		return "", nil, err
	}
	digest, err := digestOf(in)
	if err != nil {
		return "", nil, err
	}
	// Copies are made and removed one process at a time: replacing a copy that another start has just
	// begun to run would take its file away again.
	gate, err := openGate(root)
	if err != nil {
		return "", nil, err
	}
	defer gate.Close()
	target := filepath.Join(root, digest, pinnedName)
	lock, err := lockPinned(target, info.Size())
	if errors.Is(err, os.ErrNotExist) {
		if err = copyExecutable(source, target, digest); err == nil {
			lock, err = lockPinned(target, info.Size())
		}
	}
	if err != nil {
		return "", nil, err
	}
	pruneExecutables(root, digest, time.Now())
	return target, lock, nil
}

func openGate(root string) (*os.File, error) {
	if err := os.MkdirAll(root, 0o700); err != nil {
		return nil, err
	}
	gate, err := os.OpenFile(filepath.Join(root, pinGateName), os.O_RDWR|os.O_CREATE, 0o600)
	if err != nil {
		return nil, err
	}
	for deadline := time.Now().Add(pinGateWait); ; time.Sleep(pinGateDelay) {
		err = syscall.Flock(int(gate.Fd()), syscall.LOCK_EX|syscall.LOCK_NB)
		if err == nil {
			return gate, nil
		}
		if time.Now().After(deadline) {
			_ = gate.Close()
			return nil, err
		}
	}
}

func digestOf(r io.Reader) (string, error) {
	sum := sha256.New()
	if _, err := io.Copy(sum, r); err != nil {
		return "", err
	}
	return hex.EncodeToString(sum.Sum(nil))[:pinDigestLength], nil
}

// lockPinned opens a copy and marks it as in use for as long as the returned file stays open.
func lockPinned(path string, size int64) (*os.File, error) {
	fd, err := syscall.Open(path, syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_CLOEXEC, 0)
	if err != nil {
		return nil, &os.PathError{Op: "open", Path: path, Err: err}
	}
	file := os.NewFile(uintptr(fd), path)
	held := false
	defer func() {
		if !held {
			_ = file.Close()
		}
	}()
	if err := syscall.Flock(fd, syscall.LOCK_SH|syscall.LOCK_NB); err != nil {
		return nil, err
	}
	info, err := file.Stat()
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() || info.Size() != size || info.Mode().Perm()&0o100 == 0 {
		return nil, fmt.Errorf("unexpected file at %s", path)
	}
	held = true
	return file, nil
}

// copyExecutable puts a complete copy at target in one step, sharing the blocks with source on APFS.
func copyExecutable(source, target, digest string) error {
	dir := filepath.Dir(target)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	temp := filepath.Join(dir, fmt.Sprintf("%s%d-%d", pinTempPrefix, os.Getpid(), time.Now().UnixNano()))
	defer os.Remove(temp)
	if cloneFileFn(source, temp) != nil {
		_ = os.Remove(temp)
		if err := copyBytes(source, temp); err != nil {
			return err
		}
	}
	if err := os.Chmod(temp, 0o700); err != nil {
		return err
	}
	copied, err := os.Open(temp)
	if err != nil {
		return err
	}
	got, err := digestOf(copied)
	_ = copied.Close()
	if err != nil {
		return err
	}
	if got != digest { // An upgrade replaced source while it was being read.
		return errors.New("executable changed while it was copied")
	}
	return os.Rename(temp, target)
}

var cloneFileFn = cloneFile

func cloneFile(source, target string) error {
	if runtime.GOOS != "darwin" {
		return syscall.ENOTSUP
	}
	from, err := syscall.BytePtrFromString(source)
	if err != nil {
		return err
	}
	to, err := syscall.BytePtrFromString(target)
	if err != nil {
		return err
	}
	if _, _, errno := syscall.Syscall(sysClonefile, uintptr(unsafe.Pointer(from)), uintptr(unsafe.Pointer(to)), 0); errno != 0 {
		return errno
	}
	return nil
}

func copyBytes(source, target string) error {
	in, err := os.Open(source)
	if err != nil {
		return err
	}
	defer in.Close()
	out, err := os.OpenFile(target, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o700)
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, in); err != nil {
		_ = out.Close()
		return err
	}
	return out.Close()
}

// pruneExecutables removes the copies no process holds, except the one named keep, and what an
// interrupted copy left behind.
func pruneExecutables(root, keep string, now time.Time) {
	entries, err := os.ReadDir(root)
	if err != nil {
		return
	}
	for _, entry := range entries {
		if !entry.IsDir() {
			continue
		}
		dir := filepath.Join(root, entry.Name())
		files, err := os.ReadDir(dir)
		if err != nil {
			continue
		}
		for _, file := range files {
			if !strings.HasPrefix(file.Name(), pinTempPrefix) {
				continue
			}
			if info, err := file.Info(); err == nil && now.Sub(info.ModTime()) > pinLeftoverAge {
				_ = os.Remove(filepath.Join(dir, file.Name()))
			}
		}
		if entry.Name() == keep {
			continue
		}
		removeUnused(filepath.Join(dir, pinnedName))
		_ = os.Remove(dir) // Only goes away when empty.
	}
}

func removeUnused(path string) {
	fd, err := syscall.Open(path, syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_CLOEXEC, 0)
	if err != nil {
		return
	}
	defer syscall.Close(fd)
	if syscall.Flock(fd, syscall.LOCK_EX|syscall.LOCK_NB) == nil {
		_ = os.Remove(path)
	}
}
