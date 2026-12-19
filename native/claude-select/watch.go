// Server-scoped single-instance title watcher and POSIX.2 cksum implementation.
package main

import (
	"context"
	"fmt"
	"os"
	"os/signal"
	"path/filepath"
	"regexp"
	"runtime"
	"runtime/debug"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

const (
	defaultWatchInterval = 5 * time.Second
	posixCRC32Poly       = 0x04c11db7
)

var (
	watchPIDRe = regexp.MustCompile(`^[1-9][0-9]*$`)

	posixCRC32TableOnce sync.Once
	posixCRC32Table     [256]uint32

	heldWatchLocksMu sync.Mutex
	heldWatchLocks   = make(map[string]bool)
)

func initPosixCRC32Table() {
	for i := 0; i < 256; i++ {
		c := uint32(i) << 24
		for bit := 0; bit < 8; bit++ {
			if c&0x80000000 != 0 {
				c = (c << 1) ^ posixCRC32Poly
			} else {
				c <<= 1
			}
		}
		posixCRC32Table[i] = c
	}
}

// posixCksum computes the exact POSIX.2 cksum CRC-32 over data without spawning /usr/bin/cksum.
func posixCksum(data []byte) uint32 {
	posixCRC32TableOnce.Do(initPosixCRC32Table)
	var crc uint32
	for _, b := range data {
		crc = (crc << 8) ^ posixCRC32Table[byte(crc>>24)^b]
	}
	for n := uint64(len(data)); n > 0; n >>= 8 {
		crc = (crc << 8) ^ posixCRC32Table[byte(crc>>24)^byte(n&0xff)]
	}
	return ^crc
}

func watchRuntimeDir(env map[string]string) string {
	var raw string
	if env != nil {
		raw = env["CLAUDE_SELECT_RUNTIME_DIR"]
	} else {
		raw = os.Getenv("CLAUDE_SELECT_RUNTIME_DIR")
	}
	if raw != "" {
		return raw
	}
	return "/tmp"
}

func watchLockDir(root, serverPID, socketName, socketPath string) string {
	key := socketName
	if socketPath != "" {
		key = strconv.FormatUint(uint64(posixCksum([]byte(socketPath))), 10)
	}
	return filepath.Join(root, fmt.Sprintf("cs-watch-%s-%s.lock", key, serverPID))
}

func pidAlive(pidStr string) bool {
	if !watchPIDRe.MatchString(pidStr) {
		return false
	}
	pid, err := strconv.Atoi(pidStr)
	if err != nil || pid <= 0 {
		return false
	}
	err = syscall.Kill(pid, 0)
	return err == nil || err == syscall.EPERM
}

func watchLockOwner(lockDir string) string {
	raw, err := os.ReadFile(filepath.Join(lockDir, "pid"))
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(raw))
}

func serverWatcherAlive(ctx *SelectContext, root string) bool {
	if ctx == nil || ctx.Tmux == nil {
		return false
	}
	serverPIDOut, ok := ctx.Tmux.Out("display-message", "-p", "#{pid}")
	if !ok {
		return false
	}
	serverPID := strings.TrimSpace(serverPIDOut)
	if !watchPIDRe.MatchString(serverPID) {
		return false
	}
	socketPathOut, _ := ctx.Tmux.Out("display-message", "-p", "#{socket_path}")
	socketPath := strings.TrimSpace(socketPathOut)

	candidates := make([]string, 0, 2)
	if socketPath != "" {
		candidates = append(candidates, watchLockDir(root, serverPID, ctx.Tmux.SocketName, socketPath))
	}
	candidates = append(candidates, watchLockDir(root, serverPID, ctx.Tmux.SocketName, ""))
	for _, lockDir := range candidates {
		if pidAlive(watchLockOwner(lockDir)) {
			return true
		}
	}
	return false
}

func syncOnce(ctx *SelectContext, resolver *TitleResolver) {
	if ctx == nil {
		return
	}
	runJobNameFollower(ctx.ClaudeDir, defaultJobNamesStatePath(ctx.StateDir), false)
	syncNames(ctx, resolver)
}

func runWatch(ctx *SelectContext, serverPID string, root string, interval time.Duration) int {
	sigCtx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGHUP, syscall.SIGINT)
	defer stop()
	return runWatchWithContext(sigCtx, ctx, serverPID, root, interval, nil)
}

func runWatchWithContext(
	runCtx context.Context,
	ctx *SelectContext,
	serverPID string,
	root string,
	interval time.Duration,
	tickFn func(),
) int {
	if ctx == nil || ctx.Tmux == nil {
		return 1
	}
	spid := strings.TrimSpace(serverPID)
	if spid == "" {
		out, ok := ctx.Tmux.Out("display-message", "-p", "#{pid}")
		if !ok {
			return 1
		}
		spid = strings.TrimSpace(out)
	}
	if !watchPIDRe.MatchString(spid) {
		return 1
	}
	if root == "" {
		root = watchRuntimeDir(ctx.Env)
	}
	if interval <= 0 {
		interval = defaultWatchInterval
	}

	lockDir := watchLockDir(root, spid, ctx.Tmux.SocketName, ctx.Tmux.SocketPath)
	me := strconv.Itoa(os.Getpid())

	acquired, ok := acquireWatchLock(lockDir, me)
	if !ok {
		return 0
	}
	defer releaseWatchLock(lockDir, me, acquired)

	if err := os.WriteFile(filepath.Join(lockDir, "pid"), []byte(me+"\n"), 0o600); err != nil {
		return 1
	}

	if tickFn == nil {
		resolver := newTitleResolver(ctx.ClaudeDir)
		tickFn = func() {
			syncOnce(ctx, resolver)
		}
	}

	timer := time.NewTimer(interval)
	defer timer.Stop()

	firstTick := true
	for pidAlive(spid) {
		if runCtx.Err() != nil {
			return 0
		}
		tickFn()
		if firstTick {
			firstTick = false
			runtime.GC()
			debug.FreeOSMemory()
		}
		if !pidAlive(spid) {
			return 0
		}
		if !timer.Stop() {
			select {
			case <-timer.C:
			default:
			}
		}
		timer.Reset(interval)
		select {
		case <-runCtx.Done():
			return 0
		case <-timer.C:
		}
	}
	return 0
}

func acquireWatchLock(lockDir, me string) (bool, bool) {
	if err := os.Mkdir(lockDir, 0o700); err == nil {
		heldWatchLocksMu.Lock()
		heldWatchLocks[lockDir] = true
		heldWatchLocksMu.Unlock()
		return true, true
	}

	owner := watchLockOwner(lockDir)
	heldWatchLocksMu.Lock()
	alreadyHeld := heldWatchLocks[lockDir]
	if owner == me && !alreadyHeld {
		heldWatchLocks[lockDir] = true
		heldWatchLocksMu.Unlock()
		return true, true
	}
	heldWatchLocksMu.Unlock()

	if pidAlive(owner) {
		return false, false
	}

	_ = os.RemoveAll(lockDir)
	if err := os.Mkdir(lockDir, 0o700); err != nil {
		return false, false
	}
	heldWatchLocksMu.Lock()
	heldWatchLocks[lockDir] = true
	heldWatchLocksMu.Unlock()
	return true, true
}

func releaseWatchLock(lockDir, me string, held bool) {
	if !held {
		return
	}
	heldWatchLocksMu.Lock()
	delete(heldWatchLocks, lockDir)
	heldWatchLocksMu.Unlock()
	if watchLockOwner(lockDir) == me {
		_ = os.RemoveAll(lockDir)
	}
}

func startLocalWatcher(ctx *SelectContext, interval time.Duration) context.CancelFunc {
	if interval <= 0 {
		interval = defaultWatchInterval
	}
	watchCtx, cancel := context.WithCancel(context.Background())
	go func() {
		resolver := newTitleResolver(ctx.ClaudeDir)
		ticker := time.NewTicker(interval)
		defer ticker.Stop()
		for {
			syncOnce(ctx, resolver)
			select {
			case <-watchCtx.Done():
				return
			case <-ticker.C:
			}
		}
	}()
	return cancel
}
