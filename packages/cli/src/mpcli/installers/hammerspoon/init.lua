-- Terminal hotkeys.

-- Ctrl+Cmd+T: open a new Terminal window and focus it.
hs.hotkey.bind({"ctrl", "cmd"}, "T", function()
    local term = hs.application.find("com.apple.Terminal")
    if not term then
        -- Drop inherited TMUX/TMUX_PANE so a GUI-launched Terminal never sees stale tmux state.
        hs.task.new("/usr/bin/env", nil, {"-u", "TMUX", "-u", "TMUX_PANE", "/usr/bin/open", "-a", "Terminal"}):start()
    else
        hs.applescript([[
            tell application "Terminal"
                activate
                do script ""
            end tell
        ]])
    end
end)

-- Cmd+Alt+Ctrl+T: open Terminal at the front Finder window's folder (home when none).
hs.hotkey.bind({"cmd", "alt", "ctrl"}, "T", function()
    local finder_script = [[
        tell application "Finder"
            try
                return POSIX path of (target of front window as alias)
            on error
                return POSIX path of (home as alias)
            end try
        end tell
    ]]
    local ok, path = hs.applescript(finder_script)
    if ok and path ~= "" then
        -- The path is one argv element for /usr/bin/open; no shell ever sees it.
        hs.task.new("/usr/bin/env", nil, {"-u", "TMUX", "-u", "TMUX_PANE", "/usr/bin/open", "-a", "Terminal", path}):start()
    end
end)
