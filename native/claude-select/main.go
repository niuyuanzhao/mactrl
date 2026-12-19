// Pure-Go entrypoint for claude-select CLI commands and interactive tmux popup workbench.
package main

import (
	"fmt"
	"os"
	"strings"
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

func parseMenuFlags(args []string) (dir, dirFile, modeOverride, sessionOverride, sockOverride, tmuxOverride, selfOverride string) {
	for i := 0; i < len(args); i++ {
		switch args[i] {
		case "--dir":
			if i+1 < len(args) {
				i++
				dir = args[i]
			}
		case "--dir-file":
			if i+1 < len(args) {
				i++
				dirFile = args[i]
			}
		case "--mode":
			if i+1 < len(args) {
				i++
				modeOverride = args[i]
			}
		case "--session":
			if i+1 < len(args) {
				i++
				sessionOverride = args[i]
			}
		case "--tmux-sock":
			if i+1 < len(args) {
				i++
				sockOverride = args[i]
			}
		case "--tmux-bin":
			if i+1 < len(args) {
				i++
				tmuxOverride = args[i]
			}
		case "--self":
			if i+1 < len(args) {
				i++
				selfOverride = args[i]
			}
		}
	}
	return
}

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
		return openPopup(ctx, argAt(rest, 0))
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
		return cmdList(ctx, argAt(rest, 0))
	case "--sessions":
		return cmdSessions(ctx, argAt(rest, 0))
	case "--data":
		return cmdData(ctx, argAt(rest, 0))
	case "--mkdir":
		dir := argAt(rest, 0)
		if dir == "" {
			dir = ctx.Home
		}
		return cmdMkdirPrompt(dir)
	case "--xrm":
		return cmdXrmPrompt(ctx, argAt(rest, 0), argAt(rest, 1))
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
	case "--switch", "--menu", "--launcher":
		mode := "loop"
		if cmd == "--switch" {
			mode = "once"
		}
		dir, dirFile, modeOv, sessOv, sockOv, tmuxOv, selfOv := parseMenuFlags(rest)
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
			if wid, ok := ctx.Tmux.Out("display-message", "-p", "#{window_id}"); ok {
				wid = strings.TrimSpace(wid)
				if validWindowID(wid) {
					ctx.Tmux.OK("set-option", "-w", "-t", wid, "@launcher", "1")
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
	os.Exit(Dispatch(os.Args[1:], nil, nil))
}
