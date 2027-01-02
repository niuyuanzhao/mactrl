// Pure-Go entrypoint for claude-select CLI commands and interactive tmux popup workbench.
package main

import (
	"fmt"
	"os"
	"strings"
	"syscall"
	"time"
)

const usageText = `usage: claude-select [--tmux]
       claude-select --menu | --switch [--dir <dir>] | --launcher
       claude-select --enter <dir> <new|resume> [<session-id>]
       claude-select --enter-direct <claude|codex|agy> <dir> [<session-id>]
       claude-select --list [<dir>] | --sessions <dir>
       claude-select --data <recent|tools|running>
       claude-select --action <win|new|resume|tool|direct|shell|killwin|compact|detach> [args...]
       claude-select --popup [<client>] | --close-popup | --toggle-shell [<client>] | --shell-back [<client>]
       claude-select --shell | --shell-exited | --compact | --sync | --watch [<server-pid>]
       claude-select --mkdir <dir> | --xrm <ACTION> <KEY>
`

func argAt(args []string, idx int) string {
	if idx >= 0 && idx < len(args) {
		return args[idx]
	}
	return ""
}

// Dispatch executes one claude-select CLI invocation and returns its exit code.
func Dispatch(argv []string, env map[string]string, runner RunnerFunc) int {
	cmd := ""
	var rest []string
	if len(argv) > 0 {
		cmd = argv[0]
		rest = argv[1:]
	}
	if cmd == "--help" || cmd == "-h" {
		_, _ = os.Stdout.WriteString(usageText)
		return 0
	}
	if cmd == "--version" {
		_, _ = os.Stdout.WriteString("claude-select 1\n")
		return 0
	}

	var envCopy map[string]string
	if env == nil {
		envCopy = envMapFromEnviron()
	} else {
		envCopy = copyEnvMap(env)
	}
	web := takeWebClientEnv(envCopy)

	ctx, err := NewSelectContext(envCopy, runner)
	if err != nil {
		fmt.Fprintf(os.Stderr, "claude-select: %v\n", err)
		return 2
	}

	switch cmd {
	case "--popup":
		return openPopupWithExec(ctx, argAt(rest, 0), defaultExecFunc)
	case "--close-popup":
		ctx.closeMenuPanes("")
		return 0
	case "--toggle-shell":
		return toggleShell(ctx, argAt(rest, 0), ctx.Env["TMUX_PANE"])
	case "--shell-back":
		return shellBack(ctx, argAt(rest, 0), ctx.Env["TMUX_PANE"])
	case "--shell":
		return cmdShell(ctx, web, nil)
	case "--shell-exited":
		return cmdShellExited(ctx)
	case "--compact":
		if compactWindows(ctx) {
			return 0
		}
		return 1
	case "--sync":
		syncOnce(ctx, newTitleResolver(ctx.ClaudeDir))
		return 0
	case "--watch":
		return runWatch(ctx, argAt(rest, 0), "", 0)
	case "--action":
		return runAction(ctx, rest)
	case "--list":
		return cmdListTo(ctx, argAt(rest, 0), os.Stdout)
	case "--sessions":
		return cmdSessionsTo(ctx, argAt(rest, 0), os.Stdout)
	case "--data":
		return cmdDataTo(ctx, argAt(rest, 0), os.Stdout)
	case "--mkdir":
		dir := argAt(rest, 0)
		if dir == "" {
			dir = ctx.Home
		}
		return promptMkdirWith(dir, os.Stdin, os.Stdout, time.Sleep)
	case "--xrm":
		return promptXrmWith(ctx, argAt(rest, 0), argAt(rest, 1), os.Stdin, os.Stdout, time.Sleep)
	}

	dropStaleTmuxEnv(ctx, ctx.Env)
	if (cmd == "" || cmd == "--tmux") && ctx.Env["TMUX"] == "" {
		return cmdEnterTmux(ctx, web, nil)
	}

	switch cmd {
	case "--enter":
		return enterSession(ctx, argAt(rest, 0), argAt(rest, 1), argAt(rest, 2))
	case "--enter-direct":
		return enterDirect(ctx, argAt(rest, 0), argAt(rest, 1), argAt(rest, 2))
	case "--finish-window-exit":
		return finishWindowExit(ctx, 0)
	case "--switch", "--menu", "--launcher":
		mode := "loop"
		if cmd == "--switch" {
			mode = "once"
		}
		var dir, dirFile, modeOv, sessOv, sockOv, tmuxOv, selfOv string
		values := map[string]*string{
			"--dir": &dir, "--dir-file": &dirFile, "--mode": &modeOv, "--session": &sessOv,
			"--tmux-sock": &sockOv, "--tmux-bin": &tmuxOv, "--self": &selfOv,
		}
		for i := 0; i+1 < len(rest); i++ {
			if dest := values[rest[i]]; dest != nil {
				i++
				*dest = rest[i]
			}
		}
		if modeOv == "once" || modeOv == "loop" {
			mode = modeOv
		}
		if sessOv != "" {
			ctx.Session = sessOv
		}
		if selfOv != "" {
			ctx.SelfArgv = []string{selfOv}
		}
		if sockOv != "" || tmuxOv != "" {
			bin := ctx.Tmux.TmuxBin
			if tmuxOv != "" {
				bin = tmuxOv
			}
			sock := ctx.Tmux.SocketName
			if sockOv != "" {
				sock = sockOv
			}
			if tm, terr := NewSelectTmux(bin, sock, ctx.Tmux.SocketPath, runner); terr == nil {
				ctx.Tmux = tm
			}
		}
		if cmd == "--launcher" {
			pane := ctx.Env["TMUX_PANE"]
			if validPaneID(pane) {
				if info, ok := ctx.Tmux.Out("display-message", "-p", "-t", pane, "#{session_name}\t#{window_index}\t#{window_id}\t#{@launcher}"); ok {
					parts := padSplit(strings.TrimRight(info, "\n"), "\t", 4)
					sess, idx, wid, tagged := parts[0], parts[1], parts[2], parts[3]
					if sess == ctx.Session && validWindowID(wid) && (idx == "0" || tagged == "1") {
						anchorHomeWindow(ctx, wid)
					}
				}
			}
		} else if cmd == "--menu" {
			if !serverWatcherAlive(ctx, watchRuntimeDir(ctx.Env)) {
				stopWatcher := startLocalWatcher(ctx, 0)
				defer stopWatcher()
			}
		}
		return runInteractiveTUI(ctx, mode, dir, dirFile)
	default:
		return cmdDefault(ctx, web, nil)
	}
}

func main() {
	keepExecutable(os.Args, os.Environ(), syscall.Exec)
	os.Exit(Dispatch(os.Args[1:], nil, nil))
}
