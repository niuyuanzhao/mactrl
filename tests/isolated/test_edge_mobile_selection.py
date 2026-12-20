"""Mobile selection acceptance in real Edge with a private PTY and real xterm.

Seed the screen through terminal input/output, observe xterm's public selection
API, and drive the UI with trusted touch input. Clipboard writes stay in memory.
"""
from __future__ import annotations

from base64 import b64decode
from contextlib import contextmanager
import json
import re
import shlex
import sys
import time
from urllib.parse import urlsplit

from _edge_harness import expect_terminal_connected
from test_edge_systerm_winstrip_links_math import _TERMINAL_PROBE


_PHONE = (390, 844)
_MAIN = "#terminal-main-viewport"
_SYS = "#terminal-sys-viewport"
_HOST = "#keybar-host"
_KEYS = f"{_HOST} .ws-keybar"
_BAR = ".ws-sel-bar"
_HANDLE = ".ws-sel-handle"
_TOAST = "#ws-toast"

# An alternate screen gives Select All a known, empty scrollback. CUP writes
# every row including the last without scrolling the screen or adding a newline.
_DRAW = r"""import json
from pathlib import Path
import sys
lines = json.loads(Path(__file__).with_suffix('.json').read_text(encoding='utf-8'))
sys.stdout.write('\x1b[?1049h\x1b[?25l\x1b[2J' + ''.join(
    f'\x1b[{row + 1};1H{line}' for row, line in enumerate(lines)))
sys.stdout.flush()
sys.stdin.read()
"""

_GRID = r"""channel => {
    const t = window.__suiteTerms[channel];
    const r = t.element.querySelector('.xterm-screen').getBoundingClientRect();
    return [t.rows, t.cols, r.left, r.top, r.width, r.height];
}"""

_LAYOUT = r"""channel => {
    const viewport = window.__suiteTerms[channel].element.closest('[data-channel]');
    const host = document.querySelector('#keybar-host');
    const bar = host.querySelector('.ws-sel-bar');
    const rect = el => {
        const r = el.getBoundingClientRect();
        return {left: r.left, right: r.right, top: r.top, bottom: r.bottom,
                width: r.width, height: r.height};
    };
    const testHit = (el, x, y) => el.contains(document.elementFromPoint(x, y));
    const handle = role => {
        const el = document.querySelector(`.ws-sel-handle.ws-sel-${role}`);
        const r = rect(el);
        const x = (r.left + r.right) / 2, y = (r.top + r.bottom) / 2;
        return {...r, hits: [[x, y], [r.left + 3, r.top + 3], [r.right - 3, r.top + 3],
            [r.left + 3, r.bottom - 3], [r.right - 3, r.bottom - 3]].map(([x, y]) => testHit(el, x, y))};
    };
    return {width: innerWidth, stage: rect(viewport), host: rect(host), bar: rect(bar),
        header: rect(viewport.closest(channel === 'sys' ? '#sys-shell-drawer' : '#terminal-pane')
            .querySelector(channel === 'sys' ? '.ws-sys-bar' : '.ws-term-bar')),
        screen: rect(viewport.querySelector('.xterm-screen')),
        a: handle('a'), b: handle('b'),
        actions: [...bar.querySelectorAll('button')].map(el => {
            const r = rect(el);
            return {action: el.dataset.selAction, ...r,
                hit: testHit(el, (r.left + r.right) / 2, (r.top + r.bottom) / 2)};
        })};
}"""


def _open(ws):
    page = ws.open_mobile_page(viewport=_PHONE, has_touch=True, path=None)
    page.add_init_script(_TERMINAL_PROBE)
    page.goto(ws.url, wait_until="domcontentloaded")
    expect_terminal_connected(page)
    assert page.evaluate("[innerWidth, innerHeight, matchMedia('(pointer: coarse)').matches]") == [*_PHONE, True]
    page.locator(_KEYS).wait_for(state="visible")
    return page


def _seed(ws, page, channel="main"):
    viewport = _MAIN if channel == "main" else _SYS
    rows, cols, *_ = page.evaluate(_GRID, channel)
    assert rows > 12 and cols > 24, (rows, cols)
    tail = "é012345  6789 abcdefghijklmnopqrstuvwxyz"
    prefix = "M" if channel == "main" else "S"
    lines = [(f"{prefix}-{i:02d}  " + tail * cols)[:cols - 1] + "!" for i in range(rows)]
    script = ws.state / "selection-screen.py"
    script.write_text(_DRAW, encoding="utf-8")
    script.with_suffix(".json").write_text(json.dumps(lines), encoding="utf-8")
    page.locator(f"{viewport} .xterm-helper-textarea").focus()
    cmd = [sys.executable, "-I", str(script)]
    page.keyboard.insert_text("exec " + shlex.join(cmd))
    page.keyboard.press("Enter")
    page.wait_for_function(r"""([channel, lines]) => {
        const t = window.__suiteTerms[channel], b = t.buffer.active;
        return b.type === 'alternate' && b.viewportY === 0 && t.rows === lines.length
            && lines.every((line, row) => b.getLine(row)?.translateToString(false).slice(0, t.cols) === line);
    }""", arg=[channel, lines], timeout=12_000)
    return lines


def _touch(cdp, kind, point=None):
    cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": [] if point is None else [
        {"x": point[0], "y": point[1], "id": 1},
    ]})


@contextmanager
def _finger(cdp, point, *, release="touchEnd"):
    _touch(cdp, "touchStart", point)
    try:
        yield lambda x, y: _touch(cdp, "touchMove", (x, y))
    finally:
        _touch(cdp, release)


def _cell(grid, row, col):
    rows, cols, left, top, width, height = grid
    return left + (col + 0.5) * width / cols, top + (row + 0.5) * height / rows


def _long_press(page, cdp, grid, row, channel="main"):
    x, y = _cell(grid, row, grid[1] // 2)
    assert page.evaluate("([ch, x, y]) => __suiteTerms[ch].element.contains(document.elementFromPoint(x, y))",
                         [channel, x, y]), (row, x, y, grid)
    with _finger(cdp, (x, y)):
        page.locator(f"{_HOST} {_BAR}").wait_for(state="visible")


def _selection(page, text, start=None, end=None, channel="main"):
    page.wait_for_function(r"""([channel, text, start, end]) => {
        const term = window.__suiteTerms[channel];
        const p = term.getSelectionPosition();
        return term.getSelection() === text && (start ? p && p.start.x === start[0] && p.start.y === start[1]
            && p.end.x === end[0] && p.end.y === end[1] : !p);
    }""", arg=[channel, text, start, end])


def _action(page, name):
    return page.locator(f'{_HOST} {_BAR} button[data-sel-action="{name}"]')


def _active_layout(page, grid, channel="main"):
    from playwright.sync_api import expect

    expect(page.locator(_BAR)).to_have_count(1)
    expect(page.locator(f"{_HOST} {_BAR}")).to_be_visible()
    expect(page.locator(_KEYS)).to_have_count(1)
    expect(page.locator(_KEYS)).to_be_hidden()
    expect(page.locator(_HANDLE)).to_have_count(2)
    # Selection text changes synchronously; the overlays can repaint on later frames.
    page.evaluate("async () => { for (let i = 0; i < 3; i++) await new Promise(requestAnimationFrame); }")
    assert page.evaluate(_GRID, channel) == grid, "the selection bar moved or resized the xterm grid"
    layout = page.evaluate(_LAYOUT, channel)

    def overlap(a, b):
        return min(a["right"], b["right"]) > max(a["left"], b["left"]) and (
            min(a["bottom"], b["bottom"]) > max(a["top"], b["top"])
        )

    for role in ("a", "b"):
        r = layout[role]
        assert r["width"] == r["height"] == 44, layout
        assert 24 <= r["left"] < r["right"] <= layout["width"] - 24, layout
        assert layout["header"]["bottom"] <= r["top"] < r["bottom"] <= layout["host"]["top"], layout
        assert layout["stage"]["top"] <= r["top"] < r["bottom"] <= layout["stage"]["bottom"], layout
        assert not overlap(r, layout["bar"]) and not overlap(r, layout["host"]), layout
        assert all(r["hits"]), (role, layout)
    assert not overlap(layout["a"], layout["b"]), layout
    bar, host = layout["bar"], layout["host"]
    assert host["left"] <= bar["left"] < bar["right"] <= host["right"], layout
    assert bar["top"] == host["top"] and bar["bottom"] == host["bottom"], layout
    assert not overlap(bar, layout["screen"]), layout
    assert {a["action"] for a in layout["actions"]} >= {"copy", "all", "cancel"}, layout
    assert all(min(a["width"], a["height"]) >= 44 and a["hit"] for a in layout["actions"]), json.dumps(layout, ensure_ascii=False)
    return layout


def _inactive(page, grid=None, channel="main"):
    from playwright.sync_api import expect

    expect(page.locator(f"{_HANDLE}, {_BAR}")).to_have_count(0)
    expect(page.locator(_KEYS)).to_be_visible()
    _selection(page, "", channel=channel)
    if grid is not None:
        assert page.evaluate(_GRID, channel) == grid


def _writes(page):
    return page.evaluate("window.__edgeClipboard.writes")


def _assert_no_terminal_input(ws, page, start):
    unexpected = [frame for frame in ws.frames(page)[start:] if frame["direction"] == "sent"
                  and urlsplit(frame["url"]).path in {"/ws", "/ws/sys"}
                  and json.loads(frame["data"])[0] in {"stdin", "paste"}]
    assert not unexpected, unexpected


def test_edge_mobile_selection_full_lines_and_select_all_copy(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        page = _open(ws)
        lines = _seed(ws, page)
        grid = page.evaluate(_GRID, "main")
        rows, cols, *_ = grid
        before = len(ws.frames(page))
        cdp = page.context.new_cdp_session(page)
        try:
            for row in (0, rows // 2, rows - 1):
                _long_press(page, cdp, grid, row)
                _selection(page, lines[row], [0, row], [cols, row])
                _active_layout(page, grid)
                _action(page, "cancel").tap()
                _inactive(page, grid)
                assert _writes(page) == []

            _long_press(page, cdp, grid, rows - 1)
            _action(page, "all").tap()
            expected = "\n".join(lines)
            _selection(page, expected, [0, 0], [cols, rows - 1])
            _active_layout(page, grid)
            _action(page, "copy").tap()
            _inactive(page, grid)
            expect(page.locator(_TOAST)).to_have_text(f"已复制 {len(expected)} 个字符")
            assert _writes(page) == [expected]
            _assert_no_terminal_input(ws, page, before)
        finally:
            cdp.detach()


def test_edge_mobile_selection_drag_offset_crossing_and_touchcancel(edge_workspace):
    with edge_workspace() as ws:
        page = _open(ws)
        lines = _seed(ws, page)
        grid = page.evaluate(_GRID, "main")
        rows, cols, _, _, width, _ = grid
        row = rows // 2
        cw = width / cols
        cdp = page.context.new_cdp_session(page)
        before = len(ws.frames(page))
        try:
            _long_press(page, cdp, grid, row)
            _selection(page, lines[row], [0, row], [cols, row])
            layout = _active_layout(page, grid)
            page.evaluate(r"""() => {
                window.__selectionPointers = [];
                for (const type of ['pointerdown', 'pointermove', 'pointerup', 'pointercancel']) {
                    document.addEventListener(type, e => {
                        const handle = e.target.closest('.ws-sel-handle');
                        if (handle) window.__selectionPointers.push(
                            [type, e.isTrusted, e.pointerType, handle.dataset.selHandle]);
                    }, true);
                }
            }""")

            # Pull B inward before crossing; moving A all the way across an
            # edge-shifted full-width line would put the test finger off-screen.
            b = layout["b"]
            x, y = (b["left"] + b["right"]) / 2, (b["top"] + b["bottom"]) / 2
            with _finger(cdp, (x, y), release="touchCancel") as move:
                move(x + (12 - cols) * cw, y)
                _selection(page, lines[row][:12], [0, row], [12, row])
            assert ["pointercancel", True, "touch", "b"] in page.evaluate("window.__selectionPointers")
            _selection(page, lines[row][:12], [0, row], [12, row])
            layout = _active_layout(page, grid)

            # Grab the edge-shifted A off-center. A small real move must not map
            # the displaced fingertip to a later cell or a different row.
            a = layout["a"]
            x, y = a["right"] - 5, a["top"] + 5
            page.evaluate("window.__selectionPointers.length = 0")
            with _finger(cdp, (x, y)) as move:
                move(x + 2, y + 1)
                assert ["pointermove", True, "touch", "a"] in page.evaluate("window.__selectionPointers")
                _selection(page, lines[row][:12], [0, row], [12, row])
                _active_layout(page, grid)
                move(x + 9 * cw, y)
                _selection(page, lines[row][9:12], [9, row], [12, row])
                _active_layout(page, grid)  # Three characters, without overlapping targets.
                move(x + 13 * cw, y)
                _selection(page, lines[row][12:13], [12, row], [13, row])
                _active_layout(page, grid)  # One character, after crossing the other endpoint.
                move(x + 15 * cw, y)
                _selection(page, lines[row][12:15], [12, row], [15, row])
                _active_layout(page, grid)  # Same finger still controls the crossed endpoint.
            assert ["pointerup", True, "touch", "b"] in page.evaluate("window.__selectionPointers")
            _action(page, "copy").tap()
            _inactive(page, grid)
            assert _writes(page) == [lines[row][12:15]]
            _assert_no_terminal_input(ws, page, before)
        finally:
            cdp.detach()


def test_edge_mobile_selection_failed_copy_retries_and_switches_panes(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        page = _open(ws)
        lines = _seed(ws, page)
        grid = page.evaluate(_GRID, "main")
        row = grid[0] // 2
        cdp = page.context.new_cdp_session(page)
        try:
            _long_press(page, cdp, grid, row)
            page.evaluate(r"""() => {
                window.__fixtureClipboardWrite = navigator.clipboard.writeText;
                navigator.clipboard.writeText = async () => { throw new Error('fixture clipboard denial'); };
            }""")
            _action(page, "copy").tap()
            expect(page.locator(_TOAST)).to_have_text("复制失败")
            assert _writes(page) == []
            _selection(page, lines[row], [0, row], [grid[1], row])
            _active_layout(page, grid)
            page.evaluate("() => { navigator.clipboard.writeText = window.__fixtureClipboardWrite; }")
            _action(page, "copy").tap()
            _inactive(page, grid)
            assert _writes(page) == [lines[row]]

            _long_press(page, cdp, grid, row)
            page.locator('#tabs [data-pane="files"]').tap()
            expect(page.locator("#ws-main")).to_have_attribute("data-pane", "files")
            expect(page.locator(f"{_HANDLE}, {_BAR}")).to_have_count(0)
            _selection(page, "")
            page.locator('#tabs [data-pane="term"]').tap()
            _inactive(page, grid)

            _long_press(page, cdp, grid, row)
            page.locator("#sys-shell-toggle").tap()
            expect(page.locator(_SYS)).to_be_visible()
            expect(page.locator(_MAIN)).to_be_hidden()
            _inactive(page)
            page.wait_for_function(r"""() => window.__edgeFrames.some(f => f.direction === 'received'
                && new URL(f.url).pathname === '/ws/sys' && JSON.parse(f.data)[0] === 'stdout')""")
            sys_lines = _seed(ws, page, "sys")
            sys_grid = page.evaluate(_GRID, "sys")
            sys_row = sys_grid[0] // 2
            _long_press(page, cdp, sys_grid, sys_row, "sys")
            _selection(page, sys_lines[sys_row], [0, sys_row], [sys_grid[1], sys_row], "sys")
            _active_layout(page, sys_grid, "sys")
            expect(_action(page, "explain")).to_have_count(0)
            page.locator("#sys-shell-close").tap()
            _inactive(page, grid)
            _selection(page, "", channel="sys")
            assert _writes(page) == [lines[row]], "pane switches must not copy anything"
        finally:
            cdp.detach()


def test_edge_mobile_selection_explain_hands_off_the_selected_text(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(enable=("explainer",)) as ws:
        page = _open(ws)
        expect(page.locator('#tabs [data-pane="explain"]')).to_be_visible()
        lines = _seed(ws, page)
        grid = page.evaluate(_GRID, "main")
        row = grid[0] // 2
        cdp = page.context.new_cdp_session(page)
        try:
            _long_press(page, cdp, grid, row)
            _selection(page, lines[row], [0, row], [grid[1], row])
            _active_layout(page, grid)
            _action(page, "explain").tap()
            expect(page.locator("#ws-main")).to_have_attribute("data-pane", "explain")
            expect(page.locator("#explainer-panel .ex-quote-t")).to_have_text(f"[终端选区] {lines[row].strip()}")
            expect(page.locator(f"{_HANDLE}, {_BAR}")).to_have_count(0)
            _selection(page, "")
            assert _writes(page) == []
        finally:
            cdp.detach()



def test_edge_mobile_selection_repaints_and_floats_without_a_visible_keybar(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        page = _open(ws)
        lines = _seed(ws, page)
        grid = page.evaluate(_GRID, "main")
        row = 8
        cdp = page.context.new_cdp_session(page)
        try:
            _long_press(page, cdp, grid, row)
            _selection(page, lines[row], [0, row], [grid[1], row])
            _active_layout(page, grid)
            # A height-only viewport resize models the newly available layout area.
            page.set_viewport_size({"width": _PHONE[0], "height": 640})
            page.wait_for_function("rows => __suiteTerms.main.rows < rows", arg=grid[0])
            # xterm can clear its range on a real reflow; a cleared range must
            # remove the overlay. Otherwise the retained range must be reachable.
            reduced = page.evaluate(_GRID, "main")
            if page.evaluate("() => __suiteTerms.main.hasSelection()"):
                _active_layout(page, reduced)
            else:
                _inactive(page)
                _long_press(page, cdp, reduced, row)

            _action(page, "cancel").tap()
            _inactive(page)
            page.evaluate("""() => {
                document.querySelector('#keybar-host').style.display = 'none';
                visualViewport.dispatchEvent(new Event('resize'));
            }""")
            page.wait_for_function("rows => __suiteTerms.main.rows > rows", arg=reduced[0])
            x, y = _cell(page.evaluate(_GRID, "main"), row, reduced[1] // 2)
            with _finger(cdp, (x, y)):
                expect(page.locator(f"body > {_BAR}")).to_be_visible()
            assert page.evaluate(r"""row => {
                const t = __suiteTerms.main;
                const s = t.element.querySelector('.xterm-screen').getBoundingClientRect();
                const h = s.height / t.rows;
                const line = {left: s.left, right: s.right, top: s.top + row * h, bottom: s.top + (row + 1) * h};
                const bar = document.querySelector('.ws-sel-bar');
                const r = bar.getBoundingClientRect();
                const overlaps = box => box.left < r.right && box.right > r.left &&
                    box.top < r.bottom && box.bottom > r.top;
                return r.height >= 54 && !overlaps(line) &&
                    [...document.querySelectorAll('.ws-sel-handle')].every(el => !overlaps(el.getBoundingClientRect()));
            }""", row), "the floating bar overlaps text or a handle"
            page.evaluate("() => __suiteTerms.main.clearSelection()")
            expect(page.locator(f"{_HANDLE}, {_BAR}")).to_have_count(0)
            page.evaluate("() => document.querySelector('#keybar-host').style.removeProperty('display')")
            _inactive(page)
        finally:
            cdp.detach()


_NATIVE_CLIPBOARD_PROBE = r"""(() => {
    const clipboard = window.__edgeClipboard = {text: '', writes: []};
    const writeText = async text => {
        clipboard.text = String(text);
        clipboard.writes.push(clipboard.text);
    };
    Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: {
            readText: async () => clipboard.text,
            writeText,
            async write([item]) {
                const blob = await item.getType('text/plain');
                await writeText(await blob.text());
            },
        },
    });
})();"""
_SGR_MOUSE = re.compile(r"\x1b\[<(\d+);(\d+);(\d+)([Mm])")
_OSC52 = re.compile(r"\x1b\]52;[^;\x1b\x07]*;([A-Za-z0-9+/=]+)(?:\x07|\x1b\\)")


def _wait_native(read, ready, description, *, timeout=6):
    deadline = time.monotonic() + timeout
    while True:
        value = read()
        if ready(value):
            return value
        assert time.monotonic() < deadline, f"{description}: last observed {value!r}"
        time.sleep(0.05)


def _native_stream(ws, page, start, direction, message):
    return "".join(value[1] for frame in ws.frames(page)[start:]
                   if frame["direction"] == direction and urlsplit(frame["url"]).path == "/ws/sys"
                   if (value := json.loads(frame["data"]))[0] == message)


def _native_mouse(ws, page, start, grid, pane_rows):
    events = [(int(code), int(col), int(row), kind) for code, col, row, kind in
              _SGR_MOUSE.findall(_native_stream(ws, page, start, "sent", "stdin"))]
    assert all(1 <= col <= grid[1] and 1 <= row <= pane_rows for _, col, row, _ in events), events
    return events


def _native_handles(page, grid, pane_rows, *, scrolled=False):
    from playwright.sync_api import expect

    expect(page.locator(f"{_HOST} {_BAR}")).to_be_visible()
    expect(page.locator(_KEYS)).to_be_hidden()
    # Scrolling up moves the bottom anchor off-screen, so handle `a` (top focus) stays visible and `b` hides.
    if scrolled == "up":
        expect(page.locator(".ws-sel-a")).to_be_visible()
        expect(page.locator(".ws-sel-b")).to_be_hidden()
        roles = ("a",)
    elif scrolled == "down":
        expect(page.locator(".ws-sel-a")).to_be_hidden()
        expect(page.locator(".ws-sel-b")).to_be_visible()
        roles = ("b",)
    else:
        expect(page.locator(".ws-sel-a")).to_be_visible()
        expect(page.locator(".ws-sel-b")).to_be_visible()
        roles = ("a", "b")
    page.evaluate("async () => { for (let i = 0; i < 3; i++) await new Promise(requestAnimationFrame); }")
    assert page.evaluate(_GRID, "sys") == grid, "native selection moved or resized the terminal"
    layout = page.evaluate(_LAYOUT, "sys")
    assert layout["bar"]["top"] == layout["host"]["top"] >= layout["screen"]["bottom"], layout
    for role in roles:
        r = layout[role]
        assert r["width"] >= 44 and r["height"] >= 44 and all(r["hits"]), (role, layout)
        assert 24 <= r["left"] < r["right"] <= layout["width"] - 24, (role, layout)
        assert max(layout["header"]["bottom"], layout["stage"]["top"]) <= r["top"], (role, layout)
        pane_bottom = grid[3] + grid[5] * pane_rows / grid[0]
        assert r["bottom"] <= min(pane_bottom + 0.5, layout["host"]["top"], layout["stage"]["bottom"]), (role, layout)
    return layout


def test_edge_mobile_native_sgr_multiscreen_tmux_copy_and_cancel(edge_workspace):
    with edge_workspace(use_tmux=True) as ws:
        page = ws.open_mobile_page(viewport=_PHONE, path=None)
        page.add_init_script(_TERMINAL_PROBE)
        page.add_init_script(_NATIVE_CLIPBOARD_PROBE)
        page.goto(ws.url, wait_until="domcontentloaded")
        expect_terminal_connected(page)
        assert page.evaluate("[innerWidth, innerHeight, matchMedia('(pointer: coarse)').matches]") == [*_PHONE, True]
        page.locator("#sys-shell-toggle").tap()
        page.locator(f"{_SYS} .xterm-screen").wait_for(state="visible")
        page.wait_for_function("() => __suiteTerms.sys?.modes.mouseTrackingMode === 'drag'", timeout=12_000)
        page.evaluate("() => document.fonts.ready.then(() => undefined)")

        def tmux(*args):
            return ws.tmux(*args).stdout.strip()

        pane = tmux("display-message", "-t", "=shell:", "-p", "#{pane_id}")
        assert pane.startswith("%"), pane

        def pane_value(fmt):
            return tmux("display-message", "-t", pane, "-p", fmt)

        _wait_native(lambda: tmux("show-options", "-sqv", "@cs_web_selection_protocol"),
                     lambda value: value == "2", "native shell selection fragment not loaded")
        client = tmux("list-clients", "-t", "=shell", "-F", "#{client_tty} #{client_pid}")
        assert client and client == tmux("show-options", "-sqv", "@cs_web_split")
        assert pane_value("#{config_files}") == str(ws.root / "tmux.conf")
        assert tmux("show-options", "-Av", "-t", "=shell:", "mouse") == "on"
        assert tmux("show-options", "-sv", "set-clipboard") == "on"
        assert tmux("show-options", "-Av", "-t", "=shell:", "history-limit") == "100000"
        status_rows = int(tmux("show-options", "-v", "-t", "=shell:", "status"))
        assert status_rows == 2
        grid = page.evaluate(_GRID, "sys")
        rows, cols, *_ = grid
        pane_rows = rows - status_rows
        _wait_native(lambda: pane_value("#{pane_height}x#{pane_width}"),
                     lambda size: size == f"{pane_rows}x{cols}", "tmux did not adopt the mobile xterm dimensions")

        # Each numbered line is >60 columns, exactly two visual rows, without splitting a CJK cell.
        width = max(61, cols + 22)  # Leave the end token visibly intact on the second row.
        assert width <= 2 * cols, grid
        wrapped = []
        for i in range(45):
            prefix, suffix = f"LINE-{i:02d}: 测试中文 ", f" LongToken_{i:02d}_END"
            filler = "abcdefghijklmnopqrstuvwxyz0123456789"
            columns = width - len(prefix) - len("测试中文") - len(suffix)
            wrapped.append(prefix + (filler * (columns // len(filler) + 1))[:columns] + suffix)
        # A tall phone may display over half the 90 wrapped rows at once. Pad
        # with older context so the last 45 logical lines remain the wrap oracle.
        history = [f"HISTORY-{i:03d}" for i in range(3 * pane_rows)] + wrapped
        fixture = ws.state / "native-selection.txt"
        fixture.write_text("\n".join(history) + "\n", encoding="utf-8")
        ws.tmux("send-keys", "-t", pane, "-l", f"/bin/cat {shlex.quote(str(fixture))}")
        ws.tmux("send-keys", "-t", pane, "Enter")
        page.wait_for_function("() => __suiteScreen('sys').includes('LongToken_44_END')")
        assert int(pane_value("#{history_size}")) > 3 * pane_rows
        captured = ws.tmux("capture-pane", "-p", "-J", "-S", "-", "-t", pane).stdout.splitlines()
        assert [line for line in captured if line.startswith("LINE-")] == wrapped, (
            "tmux did not seed the expected wrapped logical lines"
        )
        page.locator(f"{_SYS} .xterm-helper-textarea").focus()
        assert _writes(page) == []

        def active_at(mark, writes=()):
            events = _native_mouse(ws, page, mark, grid, pane_rows)
            assert [kind for code, _, _, kind in events if code == 0] == ["M"], events
            assert any(code == 32 and kind == "M" for code, _, _, kind in events), events
            assert _writes(page) == list(writes), "native drag overwrote the clipboard"
            return events

        def shell_after(action):
            _inactive(page, grid, "sys")
            _wait_native(lambda: pane_value("#{pane_in_mode}"), lambda mode: mode == "0",
                         f"{action} left tmux in copy-mode")
            # The typed command echo cannot be mistaken for the actual output.
            page.keyboard.type(f"echo 'AFTER_'{action}_OK")
            page.keyboard.press("Enter")
            token = f"AFTER_{action}_OK"
            page.wait_for_function(r"token => __suiteScreen('sys').split('\n').includes(token)", arg=token)

        cdp = page.context.new_cdp_session(page)
        try:
            mark = len(ws.frames(page))
            _long_press(page, cdp, grid, pane_rows - 2, "sys")
            _native_handles(page, grid, pane_rows)
            _wait_native(lambda: pane_value("#{pane_mode}|#{selection_present}"),
                         lambda state: state == "copy-mode|1", "long-press did not select inside tmux")
            active_at(mark)

            def scroll_position():
                return int(pane_value("#{scroll_position}") or 0)

            # A downward finger drag reveals older history. Start on the body,
            # away from the two handles, and measure tmux's real visual-row offset.
            start_scroll = scroll_position()
            for _ in range(8):
                before = scroll_position()
                start_row, end_row = pane_rows // 8, 2 * pane_rows // 3
                for col in (cols // 4, cols // 2, 3 * cols // 4):
                    point = _cell(grid, start_row, col)
                    if page.evaluate("([x, y]) => !!document.elementFromPoint(x, y)?.closest("
                                     "'#terminal-sys-viewport')", point):
                        break
                else:
                    raise AssertionError("no terminal-body swipe start outside selection controls")
                x, y = point
                end_y = _cell(grid, end_row, 0)[1]
                with _finger(cdp, point) as move:
                    for step in range(1, 13):
                        move(x, y + (end_y - y) * step / 12)
                scrolled = _wait_native(scroll_position, lambda offset: offset > before,
                                        "trusted body swipe did not scroll tmux history")
                if scrolled - start_scroll > 2.25 * pane_rows:
                    break
            assert scrolled - start_scroll > 1.5 * pane_rows, (start_scroll, scrolled, pane_rows)
            _native_handles(page, grid, pane_rows, scrolled="up")
            events = active_at(mark)
            assert any(code == 64 for code, _, _, _ in events), events

            # Scroll ALL THE WAY BACK DOWN (even overshooting the bottom) and prove the bottom
            # handle (`b`) REAPPEARS cleanly on screen without flipping or drifting!
            for _ in range(10):
                cur = scroll_position()
                start_row, end_row = 2 * pane_rows // 3, pane_rows // 8
                for col in (cols // 4, cols // 2, 3 * cols // 4):
                    point = _cell(grid, start_row, col)
                    if page.evaluate("([x, y]) => !!document.elementFromPoint(x, y)?.closest("
                                     "'#terminal-sys-viewport')", point):
                        break
                x, y = point
                end_y = _cell(grid, end_row, 0)[1]
                with _finger(cdp, point) as move:
                    for step in range(1, 13):
                        move(x, y + (end_y - y) * step / 12)
                if cur == 0:
                    break
                _wait_native(scroll_position, lambda offset: offset < cur or offset == 0,
                             "trusted upward swipe did not scroll tmux back toward bottom")
            assert scroll_position() == 0
            # One more overshoot swipe upward at scroll=0 must keep BOTH handles visible!
            point = _cell(grid, 2 * pane_rows // 3, cols // 2)
            with _finger(cdp, point) as move:
                for step in range(1, 7):
                    move(point[0], point[1] - 24 * step)
            _native_handles(page, grid, pane_rows)

            # Scroll back up >1.5 panes again and copy clean unwrapped multi-screen text.
            for _ in range(12):
                before = scroll_position()
                point = _cell(grid, pane_rows // 8, cols // 2)
                end_y = _cell(grid, 2 * pane_rows // 3, 0)[1]
                with _finger(cdp, point) as move:
                    for step in range(1, 13):
                        move(point[0], point[1] + (end_y - point[1]) * step / 12)
                scrolled = _wait_native(scroll_position, lambda offset: offset > before,
                                        "re-scroll up did not advance tmux history")
                if scrolled - start_scroll > 2.25 * pane_rows:
                    break
            _native_handles(page, grid, pane_rows, scrolled="up")

            _action(page, "copy").tap()
            page.wait_for_function("() => __edgeClipboard.writes.length > 0")
            copied, = _writes(page)
            events = _native_mouse(ws, page, mark, grid, pane_rows)
            assert [kind for code, _, _, kind in events if code == 0] == ["M", "m"], events
            output = _native_stream(ws, page, mark, "received", "stdout")
            assert "\x1bPtmux;" not in output, "tmux OSC 52 must not be wrapped in passthrough"
            assert [b64decode(encoded, validate=True).decode("utf-8") for encoded in _OSC52.findall(output)] == [copied]
            copied_lines = copied.splitlines()
            assert len(copied_lines) > pane_rows, copied_lines
            # All interior lines, in order, must match the logical input. In
            # particular, a fake newline at any soft wrap breaks the equality.
            middle = copied_lines[1:-1]
            first = history.index(middle[0])
            assert middle == history[first:first + len(middle)], middle
            assert 2 * sum(line in wrapped for line in middle) > pane_rows, middle
            shell_after("COPY")

            # Now verify dragging the TOP handle (`a`) to the top edge: flips native anchor live,
            # auto-scrolls >1.5 panes upward, FREEZES DEAD STILL when the finger lifts (zero runaway!),
            # and copies clean unwrapped lines.
            mark = len(ws.frames(page))
            _long_press(page, cdp, grid, pane_rows - 2, "sys")
            a_box = _native_handles(page, grid, pane_rows)["a"]
            _wait_native(lambda: pane_value("#{pane_mode}|#{selection_present}"),
                         lambda state: state == "copy-mode|1", "top-handle precondition: no native selection")
            ax, ay = (a_box["left"] + a_box["right"]) / 2, (a_box["top"] + a_box["bottom"]) / 2
            top_y = grid[3] + 4
            start_scroll = scroll_position()
            with _finger(cdp, (ax, ay)) as move:
                for step in range(1, 7):
                    move(ax, ay + (top_y - ay) * step / 6)
                # Flush Chromium's coalesced touchMove while the finger stays held in the top edge zone.
                move(ax, top_y)
                deadline = time.monotonic() + 8.0
                while True:
                    scrolled_top = scroll_position()
                    if scrolled_top - start_scroll > 2.25 * pane_rows:
                        break
                    assert time.monotonic() < deadline, f"top handle autoscroll stalled at {scrolled_top}"
                    page.wait_for_timeout(80)
            # Finger lifted ("水滴定了"): tmux MUST NOT keep auto-scrolling by itself!
            page.wait_for_timeout(150)
            settled_scroll = scroll_position()
            page.wait_for_timeout(500)
            assert scroll_position() == settled_scroll, (
                f"runaway server auto-scroll after finger lift: {settled_scroll} -> {scroll_position()}"
            )
            assert settled_scroll - start_scroll > 1.5 * pane_rows, (start_scroll, settled_scroll, pane_rows)
            _native_handles(page, grid, pane_rows, scrolled="up")
            _action(page, "copy").tap()
            page.wait_for_function("() => __edgeClipboard.writes.length >= 2")
            copied_top = _writes(page)[-1]
            top_lines = copied_top.splitlines()
            assert len(top_lines) > pane_rows, top_lines
            corpus_lines = [line for line in top_lines[1:] if line.startswith(("HISTORY-", "LINE-"))]
            top_first = history.index(corpus_lines[0])
            assert corpus_lines == history[top_first:top_first + len(corpus_lines)], corpus_lines
            assert 2 * sum(line in wrapped for line in corpus_lines) > pane_rows, corpus_lines
            shell_after("TOP_HANDLE_COPY")

            writes_before_cancel = _writes(page)
            mark = len(ws.frames(page))
            _long_press(page, cdp, grid, pane_rows // 2, "sys")
            b = _native_handles(page, grid, pane_rows)["b"]
            x, y = (b["left"] + b["right"]) / 2, (b["top"] + b["bottom"]) / 2
            _wait_native(lambda: pane_value("#{pane_mode}|#{selection_present}"),
                         lambda state: state == "copy-mode|1", "Cancel precondition: no native selection")
            before_drag = active_at(mark, writes_before_cancel)
            with _finger(cdp, (x, y)) as move:
                move(x + (70 if x < _PHONE[0] / 2 else -70), y)
            after_drag = active_at(mark, writes_before_cancel)
            assert any(code == 32 for code, _, _, _ in after_drag[len(before_drag):]), (
                "dragging the end handle emitted no SGR motion", after_drag
            )
            assert pane_value("#{pane_mode}|#{selection_present}") == "copy-mode|1"
            _action(page, "cancel").tap()
            shell_after("CANCEL")
            events = _native_mouse(ws, page, mark, grid, pane_rows)
            assert [kind for code, _, _, kind in events if code == 0] == ["M", "m"], events
            # Give any late OSC 52 generated by the release time to reach the
            # clipboard probe, even after the Cancel UI is gone and typing works.
            page.wait_for_timeout(300)
            assert _writes(page) == writes_before_cancel, "Cancel overwrote the clipboard"
        finally:
            cdp.detach()
