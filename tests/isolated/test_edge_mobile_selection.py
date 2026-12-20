"""Mobile selection acceptance in real Edge with a private PTY and real xterm.

Seed the screen through terminal input/output, observe xterm's public selection
API, and drive the UI with trusted touch input. Clipboard writes stay in memory.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import shlex
import sys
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
