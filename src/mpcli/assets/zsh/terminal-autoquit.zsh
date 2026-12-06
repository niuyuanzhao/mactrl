# Terminal.app only: closing the last shell of a window closes the window, and the
# last window quits Terminal.
if [[ "$OSTYPE" == "darwin"* ]] && [[ "$TERM_PROGRAM" == "Apple_Terminal" ]]; then

    auto_quit_terminal_on_exit() {
        fc -W

        local current_tty
        current_tty=$(tty)
        [[ -z "$current_tty" ]] && return

        local window_count
        window_count=$(osascript -e 'tell application "Terminal" to count windows' 2>/dev/null)
        [[ "$window_count" =~ '^[0-9]+$' ]] || return

        if [[ "$window_count" -eq 1 ]]; then
            (osascript -e 'tell application "Terminal" to quit' &)
        else
            local escaped_tty
            escaped_tty=${current_tty//\\/\\\\}
            escaped_tty=${escaped_tty//\"/\\\"}
            (osascript -e "tell application \"Terminal\"
                repeat with the_window in windows
                    repeat with the_tab in (tabs of the_window)
                        if the tty of the_tab is equal to \"$escaped_tty\" then
                            close the_window
                            exit repeat
                        end if
                    end repeat
                end repeat
            end tell" &)
        fi
    }

    autoload -Uz add-zsh-hook
    add-zsh-hook zshexit auto_quit_terminal_on_exit
fi
