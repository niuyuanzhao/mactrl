"""Textual stylesheets for the claude-select workbench and its modals."""

from __future__ import annotations

from typing import Final

CONFIRM_MODAL_CSS: Final[str] = """
ConfirmModal {
    align: center middle;
    background: #0d1016 72%;
}
ConfirmModal:ansi {
    background: transparent;
}
#confirm-dialog {
    width: 58;
    max-width: 92%;
    height: auto;
    padding: 1 2;
    background: #1b1e25;
    border: round #5b9cf6;
}
#confirm-title {
    text-style: bold;
    color: #f0f6fc;
    margin-bottom: 1;
}
#confirm-target {
    color: #f0883e;
    text-style: bold;
    margin-bottom: 1;
}
#confirm-detail {
    color: #8b949e;
    margin-bottom: 1;
}
#confirm-actions {
    height: auto;
    align-horizontal: right;
}
#confirm-actions Button {
    margin-left: 1;
    min-width: 10;
    height: 3;
    background: #242b38;
    color: #e6edf3;
    border: tall #364152;
    text-style: none;
}
#confirm-actions Button:hover {
    background: #2f394a;
    color: #ffffff;
}
#confirm-actions Button:focus {
    background: #264166;
    color: #ffffff;
    border: tall #58a6ff;
    text-style: bold;
}
#confirm-actions #btn-confirm {
    background: #6b2229;
    color: #ffdcd7;
    border: tall #9e323c;
}
#confirm-actions #btn-confirm:hover,
#confirm-actions #btn-confirm:focus {
    background: #a62632;
    color: #ffffff;
    border: tall #ff7b72;
    text-style: bold;
}
"""

MKDIR_MODAL_CSS: Final[str] = """
MkdirModal {
    align: center middle;
    background: #0d1016 72%;
}
MkdirModal:ansi {
    background: transparent;
}
#mkdir-dialog {
    width: 58;
    max-width: 92%;
    height: auto;
    padding: 1 2;
    background: #1b1e25;
    border: round #5b9cf6;
}
#mkdir-title {
    text-style: bold;
    color: #f0f6fc;
    margin-bottom: 1;
}
#mkdir-parent {
    color: #8b949e;
    margin-bottom: 1;
}
#mkdir-input {
    background: #101318;
    border: tall #2d3340;
    color: #f0f6fc;
    margin-bottom: 1;
}
#mkdir-input:focus {
    border: tall #5b9cf6;
}
#mkdir-error {
    color: #f85149;
    height: auto;
    margin-bottom: 1;
}
#mkdir-error.empty {
    display: none;
}
#mkdir-actions {
    height: auto;
    align-horizontal: right;
}
#mkdir-actions Button {
    margin-left: 1;
    min-width: 10;
    height: 3;
    background: #242b38;
    color: #e6edf3;
    border: tall #364152;
    text-style: none;
}
#mkdir-actions Button:hover {
    background: #2f394a;
    color: #ffffff;
}
#mkdir-actions Button:focus {
    background: #264166;
    color: #ffffff;
    border: tall #58a6ff;
    text-style: bold;
}
#mkdir-actions #btn-mkdir-ok {
    background: #1f4730;
    color: #aff5b4;
    border: tall #2f6b47;
}
#mkdir-actions #btn-mkdir-ok:hover,
#mkdir-actions #btn-mkdir-ok:focus {
    background: #2d6a45;
    color: #ffffff;
    border: tall #3fb950;
    text-style: bold;
}
"""

DIRECT_MODAL_CSS: Final[str] = """
DirectModal {
    align: center middle;
    background: #0d1016 72%;
}
DirectModal:ansi {
    background: transparent;
}
#direct-dialog {
    width: 78;
    max-width: 94%;
    max-height: 88%;
    height: auto;
    padding: 1 2;
    background: #1b1e25;
    border: round #d29922;
}
#direct-title {
    text-style: bold;
    color: #f0b754;
}
#direct-location {
    color: #e6edf3;
}
#direct-hint {
    color: #8b949e;
    margin-bottom: 1;
}
#direct-choices {
    height: auto;
    margin-bottom: 1;
}
#direct-choices Button {
    width: 1fr;
    height: 1;
    min-width: 20;
    border: none;
    padding: 0 1;
    margin-bottom: 0;
    background: #242b38;
    color: #e6edf3;
    text-style: none;
}
#direct-choices Button:hover {
    background: #362814;
    color: #ffd88a;
}
#direct-choices Button:focus {
    background: #4e391b;
    color: #ffffff;
    text-style: bold;
}
#direct-history-title {
    color: #d29922;
    text-style: bold;
    margin-top: 1;
}
#direct-sessions-list {
    height: auto;
    max-height: 12;
    min-height: 2;
    background: #141820;
    border: round #2d3340;
    margin-bottom: 1;
}
#direct-sessions-list:focus {
    border: round #f0b754;
}
#direct-actions {
    height: auto;
    align-horizontal: right;
}
#direct-actions Button {
    min-width: 10;
    height: 1;
    border: none;
    padding: 0 2;
    background: #242b38;
    color: #e6edf3;
    text-style: none;
}
#direct-actions Button:hover,
#direct-actions Button:focus {
    background: #264166;
    color: #ffffff;
    border: tall #58a6ff;
    text-style: bold;
}
"""

WORKBENCH_CSS: Final[str] = """
Screen {
    background: ansi_default;
    color: #e6edf3;
    align: center middle;
}

/* ── Workbench Card (wide: centered floating card using full vertical height and moderate width) ── */
#frame {
    width: 1fr;
    max-width: 200;
    height: 1fr;
    margin: 1 2;
    background: #11151c;
    border: round #30394a;
}
/* Popup mode (once): tmux display-popup already sized the viewport, so the card fills it edge to edge. */
#frame.popup {
    margin: 0;
    max-width: 100%;
    max-height: 100%;
}

/* ── Header Bar ── */
#header {
    height: 2;
    background: #141922;
    border-bottom: solid #262e3d;
    padding: 0 2;
    align-vertical: middle;
}
#header-left {
    width: 1fr;
    height: 1;
    align-vertical: middle;
}
#brand {
    width: auto;
    color: #f0f6fc;
    text-style: bold;
    padding: 0 1 0 0;
}
#running-pill {
    width: auto;
    background: #182a20;
    color: #3fb950;
    text-style: bold;
    padding: 0 1;
    margin-right: 1;
}
#running-pill.idle {
    background: #1d222c;
    color: #7d8590;
    text-style: none;
}
#bell-pill {
    width: auto;
    background: #3b1c20;
    color: #ff7b72;
    text-style: bold;
    padding: 0 1;
    margin-right: 1;
}
#bell-pill.hidden {
    display: none;
}
#btn-shell {
    width: auto;
    min-width: 10;
    height: 1;
    border: none;
    background: #1b2838;
    color: #79c0ff;
    text-style: bold;
    padding: 0 1;
    margin-right: 1;
}
#btn-shell:hover, #btn-shell:focus {
    background: #26405e;
    color: #f0f6fc;
}
#filter-input {
    width: 36;
    min-width: 20;
    height: 1;
    border: none;
    padding: 0 1;
    background: #1a212e;
    color: #e6edf3;
}
#filter-input:focus {
    background: #20314b;
    color: #ffffff;
}

/* ── Narrow Tab Bar (hidden in wide mode) ── */
#tab-bar {
    display: none;
    height: 2;
    background: #151820;
    border-bottom: solid #262c36;
}
#tab-bar Button {
    width: 1fr;
    min-width: 6;
    height: 1;
    border: none;
    padding: 0;
    background: #151820;
    color: #8b949e;
}
#tab-bar Button:hover {
    background: #202632;
    color: #e6edf3;
}
#tab-bar Button.active-tab {
    background: #1f3352;
    color: #f0f6fc;
    text-style: bold;
}
#tab-bar Button.has-bell {
    color: #ff7b72;
    text-style: bold;
}
#tab-bar Button.active-tab.has-bell {
    background: #472025;
    color: #ffdcd7;
}

/* ── Main Workbench Columns ── */
#workspace {
    height: 1fr;
    padding: 0;
}
#left-col {
    width: 45%;
    min-width: 38;
    height: 1fr;
    padding: 0;
    border-right: solid #262e3d;
}
#right-col {
    width: 1fr;
    height: 1fr;
    padding: 0;
}
#browse-view {
    height: 1fr;
}
#sessions-view {
    display: none;
    height: 1fr;
}

/* ── Panes ── */
.pane {
    background: transparent;
    border: none;
    margin-top: 0;
}
.pane:focus-within {
    border: none;
}
#running-pane {
    height: 1fr;
}
#tools-pane {
    height: auto;
    max-height: 14;
    min-height: 4;
    border-top: solid #262e3d;
}
#tools-list {
    height: auto;
    max-height: 12;
}
#recent-pane {
    height: 46%;
}
#dirs-pane {
    height: 1fr;
    border-top: solid #262e3d;
}
#sessions-pane {
    height: 1fr;
}

.pane-header {
    height: 1;
    background: transparent;
    padding: 0 2;
}
.pane-title {
    width: auto;
    color: #8b949e;
    text-style: bold;
    padding-right: 1;
}
.pane:focus-within .pane-title {
    color: #79c0ff;
}
.pane-meta {
    width: 1fr;
    color: #596370;
    text-align: right;
}
#btn-compact {
    width: auto;
    min-width: 8;
    height: 1;
    border: none;
    background: #1b2838;
    color: #79c0ff;
    padding: 0 1;
    margin-left: 1;
}
#btn-compact:hover, #btn-compact:focus {
    background: #26405e;
    color: #f0f6fc;
}
#btn-compact.hidden {
    display: none;
}
#dirs-path {
    width: 1fr;
    color: #7d8590;
    text-align: right;
}

/* ── Dir Action Bar & Sessions Header ── */
#dir-actions {
    height: 1;
    background: transparent;
    padding: 0 1 0 2;
    border-bottom: none;
}
#dir-actions Button {
    height: 1;
    min-width: 7;
    border: none;
    padding: 0 1;
    margin-right: 1;
    background: #1b212d;
    color: #b1bac4;
}
#dir-actions Button:hover {
    background: #273142;
    color: #f0f6fc;
}
#dir-actions #btn-mkdir {
    background: #1f4730;
    color: #aff5b4;
    text-style: bold;
}
#dir-actions #btn-mkdir:hover,
#dir-actions #btn-mkdir:focus {
    background: #2d6a45;
    color: #ffffff;
}
#dir-actions #btn-new {
    background: #1b2c3d;
    color: #79c0ff;
}
#dir-actions #btn-new:hover {
    background: #243c54;
    color: #a5d6ff;
}
#dir-actions #btn-direct,
#sessions-header #btn-sess-direct {
    background: #362814;
    color: #f0b754;
    margin-right: 1;
}
#dir-actions #btn-direct:hover,
#dir-actions #btn-direct:focus,
#sessions-header #btn-sess-direct:hover,
#sessions-header #btn-sess-direct:focus {
    background: #4e391b;
    color: #ffd88a;
}
#dir-actions #btn-home,
#dir-actions #btn-root {
    min-width: 3;
    padding: 0 1;
}

#sessions-header {
    height: 2;
    background: transparent;
    padding: 0 1;
    border-bottom: solid #232a36;
}
#sessions-header Button {
    height: 1;
    min-width: 8;
    border: none;
    padding: 0 1;
    background: #1b212d;
    color: #c9d1d9;
}
#sessions-header Button:hover {
    background: #273142;
    color: #f0f6fc;
}
#sessions-header #btn-sess-new {
    background: #182d22;
    color: #7ee787;
}
#sessions-header #btn-sess-new:hover {
    background: #224030;
    color: #aff5b4;
}
#sessions-title {
    width: 1fr;
    color: #f0f6fc;
    text-style: bold;
    padding: 0 1;
}

/* ── Lists & Rows ── */
ActionListView {
    height: 1fr;
    background: transparent;
    padding: 0 1;
    scrollbar-size-vertical: 1;
}
ActionListView > SelectableRow {
    padding: 0 1;
    height: auto;
    background: transparent;
    border-left: outer transparent;
}
ActionListView > SelectableRow.win-row {
    height: 1;
}
ActionListView > SelectableRow.sess-row {
    height: 1;
}
/* Wide: main text left, dim aux column right-aligned on the same line. */
.row-line {
    height: 1;
    width: 1fr;
    layout: horizontal;
}
.row-main {
    width: 1fr;
    text-wrap: nowrap;
    text-overflow: ellipsis;
}
.row-aux {
    width: auto;
    max-width: 52%;
    padding-left: 2;
    text-wrap: nowrap;
    text-overflow: ellipsis;
}
ActionListView > SelectableRow.tool-row,
ActionListView > SelectableRow.proj-row,
ActionListView > SelectableRow.dir-row,
ActionListView > SelectableRow.empty-row {
    height: 1;
}
ActionListView > SelectableRow.bell {
    background: #2a171c;
    border-left: outer #f85149;
}
ActionListView > SelectableRow.-hovered {
    background: #1a202b;
}
/* Wide: only the focused list renders a selection bar so the four panes do not compete. */
ActionListView > SelectableRow.-highlight {
    background: transparent;
    border-left: outer transparent;
}
ActionListView:focus > SelectableRow.-highlight {
    background: #1e314d;
    border-left: outer #58a6ff;
}
ActionListView:focus > SelectableRow.bell.-highlight {
    background: #4b1f24;
    border-left: outer #ff7b72;
}
.row-text {
    width: 1fr;
}

/* ── Sessions Open State ── */
Screen.sessions-open #browse-view {
    display: none;
}
Screen.sessions-open #sessions-view {
    display: block;
}

/* ── Narrow Layout (< 96 cols) ── */
Screen.narrow {
    background: #111419;
    align: left top;
}
Screen.narrow #frame {
    max-width: 100%;
    max-height: 100%;
    margin: 0;
    border: none;
    background: #111419;
}
Screen.narrow #header {
    layout: vertical;
    height: 2;
    background: #181c23;
    border-bottom: none;
    padding: 0 1;
}
Screen.narrow #header-left {
    width: 1fr;
    height: 1;
}
Screen.narrow #filter-input {
    width: 1fr;
    min-width: 10;
    background: #0e1116;
}
Screen.narrow #tab-bar {
    display: block;
}
Screen.narrow.sessions-open #tab-bar {
    display: none;
}
Screen.narrow #workspace {
    padding: 0;
}
/* Narrow: boxed panes, two-line window and session rows, and a chip-style footer. */
Screen.narrow .pane {
    background: #15171c;
    border: round #2d3340;
}
Screen.narrow .pane:focus-within {
    border: round #5b9cf6;
}
Screen.narrow #tools-pane,
Screen.narrow #dirs-pane {
    border: round #2d3340;
}
Screen.narrow .pane-header {
    background: #1b1e25;
    padding: 0 1;
}
Screen.narrow .pane-title {
    color: #c9d1d9;
}
Screen.narrow .pane:focus-within .pane-title {
    color: #79c0ff;
}
Screen.narrow #dir-actions {
    height: 2;
    padding: 0 1;
    background: #181b22;
    border-bottom: solid #232833;
}
Screen.narrow #sessions-header {
    background: #1b1e25;
}
Screen.narrow ActionListView {
    background: #15171c;
    padding: 0;
}
Screen.narrow ActionListView > SelectableRow {
    padding: 0 1;
}
Screen.narrow ActionListView > SelectableRow.-highlight {
    background: #202836;
    border-left: outer #41587a;
}
Screen.narrow ActionListView:focus > SelectableRow.-highlight {
    background: #233857;
    border-left: outer #5b9cf6;
}
Screen.narrow ActionListView > SelectableRow.win-row,
Screen.narrow ActionListView > SelectableRow.sess-row {
    height: 2;
}
Screen.narrow .win-row .row-line,
Screen.narrow .sess-row .row-line {
    layout: vertical;
    height: auto;
}
Screen.narrow .win-row .row-main,
Screen.narrow .sess-row .row-main,
Screen.narrow .win-row .row-aux,
Screen.narrow .sess-row .row-aux {
    width: 100%;
    max-width: 100%;
}
Screen.narrow .win-row .row-aux,
Screen.narrow .sess-row .row-aux {
    padding-left: 2;
}
/* Narrow: recent projects stay on one inline line (name · ● #N · meta). */
Screen.narrow .proj-row .row-main {
    width: auto;
    max-width: 100%;
}
Screen.narrow .proj-row .row-aux {
    width: auto;
    max-width: 100%;
    padding-left: 2;
}
Screen.narrow Footer {
    height: 1;
    border-top: none;
    background: #181c23;
    color: #8b949e;
    padding: 0;
}
Screen.narrow Footer .footer-key--key {
    background: #232a36;
    text-style: none;
}
Screen.narrow Footer .footer-key--description {
    color: #c9d1d9;
}
Screen.narrow #left-col {
    width: 1fr;
    min-width: 0;
    padding: 0;
    border-right: none;
}
Screen.narrow #right-col {
    width: 1fr;
    padding: 0;
}
Screen.narrow.tab-running #left-col { display: block; }
Screen.narrow.tab-running #running-pane { display: block; height: 1fr; }
Screen.narrow.tab-running #tools-pane { display: none; }
Screen.narrow.tab-running #right-col { display: none; }

Screen.narrow.tab-tools #left-col { display: block; }
Screen.narrow.tab-tools #running-pane { display: none; }
Screen.narrow.tab-tools #tools-pane { display: block; height: 1fr; max-height: 100%; }
Screen.narrow.tab-tools #tools-list { height: 1fr; max-height: 100%; }
Screen.narrow.tab-tools #right-col { display: none; }

Screen.narrow.tab-recent #left-col { display: none; }
Screen.narrow.tab-recent #right-col { display: block; }
Screen.narrow.tab-recent #recent-pane { display: block; height: 1fr; }
Screen.narrow.tab-recent #dirs-pane { display: none; }

Screen.narrow.tab-dirs #left-col { display: none; }
Screen.narrow.tab-dirs #right-col { display: block; }
Screen.narrow.tab-dirs #recent-pane { display: none; }
Screen.narrow.tab-dirs #dirs-pane { display: block; height: 1fr; }

Screen.narrow.sessions-open #left-col { display: none; }
Screen.narrow.sessions-open #right-col { display: block; }
Screen.narrow.sessions-open #browse-view { display: none; }
Screen.narrow.sessions-open #sessions-view { display: block; }

/* ── Footer (wide: clean single status bar at bottom of #frame) ── */
Footer {
    dock: none;
    height: 2;
    background: #141922;
    border-top: solid #262e3d;
    color: #6e7681;
    padding: 0 2;
}
Footer .footer-key--key {
    background: transparent;
    color: #79c0ff;
    text-style: bold;
}
Footer .footer-key--description {
    color: #7d8590;
}
"""
