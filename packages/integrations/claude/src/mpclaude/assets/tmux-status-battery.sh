#!/bin/sh
# Battery cell under the Redraw button of the two-row tmux status bar
# (started by tmux.conf as a #() status job).
#
# Why a separate script instead of pmset inside the #() command: the job
# command passes through strftime, so every % in it is consumed (%H becomes the
# hour, %% becomes %). Parsing pmset needs % (it is part of the data, and the
# shell ${v%%,*} and awk printf use it too). Any % in the command string, even
# written as %%%%, makes the job render an empty string silently. Keeping all %
# in this file leaves the tmux.conf line free of %. Job output is not passed
# through strftime again, so a % in the output is safe.
#
# Output is always exactly 8 display columns, matching ` <redraw label> ` in
# the row above. The button is right-aligned, so a width mismatch would make
# the two rows' left edges uneven. Without a battery, or when parsing fails,
# the output is 8 spaces and the cell never collapses.
#
# The script emits its own #[...] style blocks (tmux parses style blocks in job
# output). Styles are split into comma-free blocks #[bg=x]#[fg=y]#[bold],
# because a comma inside #{?...} is taken as a separator; the same form stays
# safe if this output ever moves into a conditional.
#
# Colors change only when an alert is due; otherwise the cell is green like the
# row above, so the button reads as one two-row block:
#   on AC (charging +, charged =, attached but not charging =)  green colour28
#   discharging at 20% or less                                  orange colour130
#   discharging at 10% or less                                  red colour196 (bell color)
#
# Symbols are ASCII (+ = -). Emoji such as battery or plug icons are East Asian
# Wide, and the width a phone font actually draws does not always match the
# standard, which would shift the right button. ASCII is always one column.
#
# Usage: no argument reads `pmset -g batt`; a readable file argument is parsed
# as pmset output instead (regression tests).

set -u

if [ -n "${1:-}" ] && [ -r "$1" ]; then
    cat "$1"
else
    pmset -g batt 2>/dev/null
fi | awk '
    # The power source line is the least ambiguous signal:
    # Now drawing from (AC Power) or (Battery Power), in single quotes.
    /Now drawing from/ { ac = ($0 ~ /AC Power/); next }

    # " -InternalBattery-0 (id=7602275)<TAB>100%; discharging; 5:30 remaining present: true"
    # Desktops (Mac mini, Mac Studio) have no such line; found stays 0 and END
    # prints the 8-space fallback.
    /InternalBattery/ {
        if (!match($0, /[0-9]+%/)) next
        pct = substr($0, RSTART, RLENGTH - 1) + 0
        n = split($0, f, /; */)
        st = (n >= 2) ? f[2] : ""
        found = 1
    }

    END {
        if (!found) { printf "        "; exit }

        # The power source decides first: unplugged always means discharging.
        # On AC, every state word in the pmset binary falls in one of two groups:
        #   charging (+): charging, finishing charge (topping off, still charging)
        #   attached, not charging (=): charged (full), Not Charging (optimized
        #   charging or thermal hold)
        # "not charging" must be excluded before matching "charging", because it
        # contains "charging". tolower() normalizes case, which pmset does not
        # keep consistent across states (charging vs Not Charging).
        stl = tolower(st)
        if (!ac)                                            sym = "-"
        else if (stl ~ /not charging/)                      sym = "="
        else if (stl ~ /charging/ || stl ~ /finishing charge/) sym = "+"
        else                                                sym = "="

        bg = "colour28"
        if (!ac && pct <= 10)      bg = "colour196"
        else if (!ac && pct <= 20) bg = "colour130"

        # " + 100% " = 1+1+1+3+1+1 = 8 columns. %3d right-aligns, so a
        # one-digit charge does not narrow the cell.
        printf "#[bg=%s]#[fg=colour231]#[bold] %s %3d%% ", bg, sym, pct
    }
'
