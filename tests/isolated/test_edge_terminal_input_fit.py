"""Frozen terminal acceptance: live Edge/xterm, Workspace WS, and private PTYs.

The browser frame tap observes, but does not supply, application traffic. The raw
recorder is a short-lived program inside the fixture's own PTY (or tmux pane).
Clipboard contents are synthetic: a browser ClipboardEvent with a DataTransfer,
or the fixture's clipboard adapter. Neither path reads the host pasteboard.
"""
from __future__ import annotations

import json
import shlex
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest


_MAIN = "#terminal-main-viewport"
_TEXTAREA = f"{_MAIN} .xterm-helper-textarea"
_SCREEN = f"{_MAIN} .xterm-screen"
_KEYBAR = "#keybar-host .ws-keybar"
_REPLAY_LIMIT = 262_144  # Frozen protocol: decoded characters before the mode prefix.
_READY = "PTY_RECORDER_READY"
_LATEST = "REPLAY_LATEST_MARKER"
_PASTE = "first line\n  second line"

# Expose only the real instance for observing its geometry, buffer and modes. Proxying
# construction forwards unchanged to the pinned browser asset and never calls term.input.
_TERM_PROBE = r"""(() => {
    let terminal;
    Object.defineProperty(window, 'Terminal', {
        configurable: true,
        get: () => terminal,
        set(ctor) {
            if (typeof ctor !== 'function') { terminal = ctor; return; }
            terminal = new Proxy(ctor, {
                construct(target, args, newTarget) {
                    const term = Reflect.construct(target, args, newTarget);
                    const open = term.open;
                    term.open = function (element) {
                        const result = open.call(this, element);
                        if (element.closest('#terminal-main-viewport')) window.__inputTerm = this;
                        return result;
                    };
                    return term;
                },
            });
        },
    });
    window.__inputSocket = () => [...window.__edgeSockets].reverse().find(
        socket => new URL(socket.url).pathname === '/ws');
    window.__inputScreen = () => {
        const t = window.__inputTerm;
        const b = t.buffer.active;
        return Array.from({length: t.rows}, (_, i) =>
            b.getLine(b.viewportY + i)?.translateToString(true) ?? '').join('\n');
    };
})();"""

_RECORDER = rf"""import os
import sys
import tty

out, mode = sys.argv[1:]
ready, latest = {_READY!r}, {_LATEST!r}
tty.setraw(0)
controls = dict(plain='\x1b[?2004l', bracket='\x1b[?2004h',
                replay='\x1b[?1049h\x1b[?1002h\x1b[?1006h\x1b[?2004h')[mode]
with open(out, 'wb', buffering=0) as received:
    sys.stdout.write(controls + '\x1b[2J\x1b[3;1H' + ready)
    sys.stdout.flush()
    if mode == 'replay':
        # Wait for a browser key so the test can measure the real output after the modes.
        received.write(os.read(0, 1))
        sys.stdout.write(('0123456789' * 8 + '\r\n') * 5300)
        sys.stdout.write('\x1b[2J\x1b[3;1H' + latest)
        sys.stdout.flush()
    while data := os.read(0, 4096):
        received.write(data)
"""


def _open(ws, *, mobile=False, platform=None):
    page = (ws.open_mobile_page(viewport=(393, 852), has_touch=True, path=None)
            if mobile else ws.open_page(path=None))
    page.add_init_script(_TERM_PROBE)
    if platform is not None:
        cdp = page.context.new_cdp_session(page)
        cdp.send("Emulation.setUserAgentOverride", {
            "platform": platform, "userAgent": page.evaluate("navigator.userAgent"),
        })
    page.goto(ws.url, wait_until="domcontentloaded")
    _ready(page)
    if platform is not None:
        assert page.evaluate("navigator.platform") == platform
    return page


def _ready(page):
    page.locator(_SCREEN).wait_for(state="visible", timeout=12_000)
    page.wait_for_function(r"""() => window.__inputTerm?.textarea
        && window.__inputSocket()?.readyState === WebSocket.OPEN
        && window.__edgeFrames.some(f => f.direction === 'received'
            && new URL(f.url).pathname === '/ws' && JSON.parse(f.data)[0] === 'stdout')""",
                           timeout=12_000)


def _until(page, predicate, description, *, timeout=8):
    deadline = time.monotonic() + timeout
    while True:
        result = predicate()
        if result:
            return result
        assert time.monotonic() < deadline, f"timed out waiting for {description}"
        page.wait_for_timeout(25)


def _messages(ws, page, start=0, *, direction="sent"):
    return [json.loads(frame["data"]) for frame in ws.frames(page)[start:]
            if frame["direction"] == direction and urlsplit(frame["url"]).path == "/ws"]


def _stdin(ws, page, start):
    return [frame[1] for frame in _messages(ws, page, start) if frame[0] == "stdin"]


def _stdout(ws, page, start):
    return "".join(frame[1] for frame in _messages(ws, page, start, direction="received")
                   if frame[0] == "stdout")


def _focus(page):
    page.locator(_TEXTAREA).focus()
    assert page.evaluate("document.activeElement === window.__inputTerm.textarea")


def _settle(page, ms=180):
    # Observe late xterm composition/textarea timers and duplicate input after the action.
    page.wait_for_timeout(ms)


def _screen_has(page, text):
    page.wait_for_function("text => window.__inputScreen().includes(text)", arg=text, timeout=12_000)


def _tmux_pane(ws, page):
    # A PTY handshake is not evidence that its tmux client has attached to the target pane.
    def pane():
        result = ws.tmux("list-clients", "-t", "=code", "-F", "#{pane_id}", check=False)
        ids = result.stdout.splitlines()
        return ids[0] if result.returncode == 0 and len(ids) == 1 and ids[0].startswith("%") else None

    return _until(page, pane, "one real private =code tmux client and its pane")


def _record(ws, page, mode, pane=None):
    script = ws.state / "terminal-recorder.py"
    script.write_text(_RECORDER, encoding="utf-8")
    received = ws.state / "terminal-input.bin"
    argv = [sys.executable, "-I", str(script), str(received), mode]
    if pane is None:
        _focus(page)
        page.keyboard.insert_text("exec " + shlex.join(argv))
        page.keyboard.press("Enter")
    else:
        ws.tmux("respawn-pane", "-k", "-t", pane, *argv)
    _until(page, received.exists, "raw recorder startup")
    _screen_has(page, _READY)
    if pane is not None:
        flag = "1" if mode == "bracket" else "0"
        _until(page, lambda: ws.tmux("display-message", "-p", "-t", pane,
                                    "#{bracket_paste_flag}").stdout.strip() == flag,
               f"pane bracket_paste_flag={flag} (recorder precondition)")
    return received


def _received(page, path: Path, expected: bytes):
    try:
        _until(page, lambda: path.stat().st_size >= len(expected), "expected byte count in the raw PTY")
    except AssertionError as exc:
        exc.add_note(f"PTY received {path.read_bytes()!r}; expected {expected!r}")
        raise
    _settle(page)
    assert path.read_bytes() == expected


def _paste_event(page, text):
    return page.locator(_TEXTAREA).evaluate(r"""(element, text) => {
        const data = new DataTransfer();
        data.setData('text/plain', text);
        const event = new ClipboardEvent('paste', {clipboardData: data, bubbles: true, cancelable: true});
        element.dispatchEvent(event);
        return event.defaultPrevented;
    }""", text)


def _key(cdp, key, code, vk, modifiers=0, *, text=None):
    params = {"key": key, "code": code, "windowsVirtualKeyCode": vk,
              "nativeVirtualKeyCode": vk, "modifiers": modifiers}
    cdp.send("Input.dispatchKeyEvent", {"type": "rawKeyDown" if text is None else "keyDown",
                                       **params, **({"text": text} if text is not None else {})})
    cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", **params})


@pytest.mark.parametrize("source", ["physical", "rapid"])
def test_edge_xterm_live_typing_reaches_pty_once(edge_workspace, source):
    with edge_workspace() as ws:  # Terminal and shell are core, not --enable bundles.
        page = _open(ws)
        received = _record(ws, page, "plain")
        _focus(page)
        start = len(ws.frames(page))
        cdp = page.context.new_cdp_session(page)
        if source == "physical":
            text = "Quick  Brown fox"
            for ch in text:
                code = "Space" if ch == " " else "Key" + ch.upper()
                _key(cdp, ch, code, ord(ch.upper()), 8 if ch.isupper() else 0, text=ch)
        else:
            # An uninterrupted burst through Blink's native input-only path, including repeats.
            text = "llabcdef中文输入abcdefghijklmnopqrst"
            for ch in text:
                cdp.send("Input.insertText", {"text": ch})
        _received(page, received, text.encode())
        assert _stdin(ws, page, start) == list(text)
        if source == "physical":
            assert page.locator(_TEXTAREA).input_value() == "", "physical input left stale textarea data"


@pytest.mark.parametrize("composition", [False, True], ids=["punctuation", "composition"])
def test_edge_xterm_patch7_blink_char_followed_by_independent_input(edge_workspace, composition):
    with edge_workspace() as ws:
        page = _open(ws)
        _focus(page)
        page.locator(_TEXTAREA).evaluate(r"""ta => {
            window.__imeEvents = [];
            for (const type of ['keydown', 'keyup', 'keypress', 'input', 'compositionstart',
                                'compositionupdate', 'compositionend']) {
                ta.addEventListener(type, e => window.__imeEvents.push([type, e.isTrusted]), true);
            }
        }""")
        cdp = page.context.new_cdp_session(page)
        start = len(ws.frames(page))
        cdp.send("Input.dispatchKeyEvent", {"type": "char", "text": "，", "unmodifiedText": "，", "key": "，"})
        # Required stimulus: no keyup to reset the keypress latch. This is not dispatchEvent().
        assert page.evaluate("window.__imeEvents.splice(0)") == [["keypress", True], ["input", True]]
        if composition:
            for spelling in ("ni", "nihao"):
                cdp.send("Input.imeSetComposition", {"text": spelling, "selectionStart": len(spelling),
                                                      "selectionEnd": len(spelling)})
            assert _stdin(ws, page, start) == ["，"], "uncommitted preedit reached stdin"
            cdp.send("Input.insertText", {"text": "你好"})
            _until(page, lambda: "你好" in _stdin(ws, page, start), "one committed phrase")
            sequence = page.evaluate("window.__imeEvents.splice(0)")
            assert sequence.count(["compositionstart", True]) == 1
            assert ["compositionupdate", True] in sequence
            # Blink's CDP commit emits compositionend but can mark it untrusted. Verify
            # the event and the committed wire data, not that engine-specific flag.
            assert [kind for kind, _ in sequence].count("compositionend") == 1
        cdp.send("Input.insertText", {"text": "。"})
        assert page.evaluate("window.__imeEvents.splice(0)") == [["input", True]]
        _settle(page, 300)
        assert _stdin(ws, page, start) == (["，", "你好", "。"] if composition else ["，", "。"])


# CDP modifier bits: Alt=1, Ctrl=2, Meta=4, Shift=8. None leaves default arbitration to xterm.
_CHAT_KEYS = {
    "newline": [("Enter", "Enter", 13, 8, ["\n"], [True]),
                ("Enter", "Enter", 13, 0, ["\r"], None),
                ("Enter", "Enter", 13, 1, ["\x1b\r"], None),
                ("Enter", "Enter", 13, 2, ["\r"], None),
                ("Enter", "Enter", 13, 4, ["\r"], None)],
    "undo": [("z", "KeyZ", 90, 2, ["\x1f"], [True]),
             ("z", "KeyZ", 90, 4, ["\x1f"], [True]),
             ("z", "KeyZ", 90, 10, None, [False]),
             ("z", "KeyZ", 90, 12, None, None),
             ("z", "KeyZ", 90, 6, None, None),
             ("a", "KeyA", 65, 2, ["\x01"], None)],
    "linux-paste": [("v", "KeyV", 86, 3, ["\x1b\x16"], None),
                    ("v", "KeyV", 86, 2, [], [False]),
                    ("v", "KeyV", 86, 10, [], [False])],
    "apple-paste": [("v", "KeyV", 86, 2, ["\x16"], None)],
}


@pytest.mark.parametrize("group", _CHAT_KEYS)
def test_edge_chat_key_bytes_and_default_arbitration(edge_workspace, group):
    with edge_workspace() as ws:
        page = _open(ws, platform="Linux x86_64" if group == "linux-paste" else "MacIntel")
        _focus(page)
        page.evaluate(r"""() => {
            window.__keyDefaults = [];
            document.addEventListener('keydown', e => window.__keyDefaults.push(e.defaultPrevented));
            // Sample at document after xterm; block otherwise unhandled system-level shortcuts
            // only at window. This also prevents reaching the real macOS pasteboard.
            window.addEventListener('keydown', e => {
                if (e.ctrlKey || e.altKey || e.metaKey) e.preventDefault();
            });
        }""")
        cdp = page.context.new_cdp_session(page)
        start = len(ws.frames(page))
        _key(cdp, "z", "KeyZ", 90, text="z")
        assert _stdin(ws, page, start) == ["z"], "trusted key / live wire positive control"
        mismatches = []
        for key, code, vk, mods, wanted, defaults in _CHAT_KEYS[group]:
            start = len(ws.frames(page))
            page.evaluate("window.__keyDefaults.length = 0")
            _key(cdp, key, code, vk, mods)
            _settle(page)
            actual = _stdin(ws, page, start)
            prevented = page.evaluate("window.__keyDefaults")
            if (wanted is not None and actual != wanted) or (wanted is None and "\x1f" in actual):
                mismatches.append(f"{key}/{mods}: stdin {actual!r}, expected {wanted!r} (None = no undo)")
            if defaults is not None and prevented != defaults:
                mismatches.append(f"{key}/{mods}: defaultPrevented {prevented!r}, expected {defaults!r}")
            if group == "newline" and not mods and prevented == [True]:
                mismatches.append("plain Enter was consumed by the application remap")
        assert not mismatches, "\n".join(mismatches)


@pytest.mark.parametrize("source,bracketed", [("event", True), ("clipboard", True), ("event", False)])
def test_edge_paste_event_and_clipboard_reach_tmux_pane_once(edge_workspace, source, bracketed):
    with edge_workspace(use_tmux=True) as ws:
        page = _open(ws, mobile=source == "clipboard")
        received = _record(ws, page, "bracket" if bracketed else "plain", _tmux_pane(ws, page))
        _focus(page)
        start = len(ws.frames(page))
        if source == "clipboard":
            page.evaluate("text => { window.__edgeClipboard.text = text; }", _PASTE)
            page.locator(f"{_KEYBAR} [data-action=paste-text]").tap()
        else:
            assert _paste_event(page, _PASTE), "workspace must suppress xterm's independent paste handler"
        expected = _PASTE.replace("\n", "\r").encode()
        if bracketed:
            expected = b"\x1b[200~" + expected + b"\x1b[201~"
        _received(page, received, expected)
        assert [f for f in _messages(ws, page, start) if f[0] in {"paste", "stdin"}] == [["paste", _PASTE]]
        assert [f for f in _messages(ws, page, start, direction="received") if f[0] == "paste_local"] == []
        buffers = ws.tmux("list-buffers", "-F", "#{buffer_name}")
        assert "workspace-paste" not in buffers.stdout.splitlines()


def test_edge_tap_keybar_sticky_shift_aligns_with_physical_keys(edge_workspace):
    with edge_workspace() as ws:
        page = _open(ws, mobile=True)
        viewport = page.evaluate("[innerWidth, innerHeight, matchMedia('(pointer: coarse)').matches]")
        assert viewport == [393, 852, True]
        _focus(page)
        shift = page.locator(f"{_KEYBAR} button[data-k=shift]")
        tab = page.locator(f"{_KEYBAR} button[data-k=tab]")
        enter = page.locator(f"{_KEYBAR} button[data-k=enter]")
        start = len(ws.frames(page))
        shift.tap()
        assert shift.get_attribute("aria-pressed") == "true"
        tab.tap()
        assert shift.get_attribute("aria-pressed") == "false"
        tab.tap()
        shift.tap()
        shift.tap()
        enter.tap()
        tab.tap()
        assert shift.get_attribute("aria-pressed") == "true"
        shift.tap()
        enter.tap()
        page.locator(f"{_KEYBAR} button[data-k=redraw]").tap()
        _settle(page)
        assert _stdin(ws, page, start) == ["\x1b[Z", "\t", "\n", "\x1b[Z", "\r", "\x0c"]
        assert page.evaluate("document.activeElement === window.__inputTerm.textarea")


def test_edge_touch_keybar_repeats_arrows_only_until_finger_releases(edge_workspace):
    with edge_workspace() as ws:
        page = _open(ws, mobile=True)
        _focus(page)
        arrow = page.locator(f"{_KEYBAR} button[data-k=left]")
        arrow.scroll_into_view_if_needed()
        box = arrow.bounding_box()
        point = {"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2}
        cdp = page.context.new_cdp_session(page)
        start = len(ws.frames(page))
        arrow.evaluate(r"""btn => {
            const trace = window.__holdTrace = [];
            const send = WebSocket.prototype.send;
            WebSocket.prototype.send = function (data) {
                if (new URL(this.url).pathname === '/ws') {
                    const message = JSON.parse(data);
                    if (message[0] === 'stdin') trace.push(message);
                }
                return Reflect.apply(send, this, arguments);
            };
            // Stamp the actual event at ancestor capture, before any target handler.
            // Observe send invocation here; compare delivery separately with the fixture tap.
            document.addEventListener('pointerup', e => {
                trace.push(['release', e.pointerType, e.isTrusted, e.target === btn]);
            }, {capture: true, once: true});
        }""")
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [point]})
        try:
            _until(page, lambda: len(_stdin(ws, page, start)) >= 3, "at least three reports while holding Left")
        finally:
            cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        _settle(page, 300)
        trace = page.evaluate("window.__holdTrace")
        count = len(trace) - 1
        assert count >= 3 and trace == [["stdin", "\x1b[D"]] * count + [["release", "touch", True, True]], (
            f"expected only Left reports before one trusted pointerup: {trace!r}"
        )
        assert _stdin(ws, page, start) == ["\x1b[D"] * count, "observed sends differ from real socket traffic"


def test_edge_touch_image_picker_is_native_and_layout_backed(edge_workspace):
    with edge_workspace() as ws:
        page = _open(ws, mobile=True)
        label = page.locator(f"{_KEYBAR} [data-action=paste-image]")
        label.wait_for(state="visible")
        layout = label.evaluate(r"""label => {
            const file = label.control;
            const box = label.getBoundingClientRect();
            const neighbor = label.parentElement.querySelector('button[data-k]');
            const rect = file?.getBoundingClientRect();
            if (file) {
                window.__pickerClicks = [];
                file.addEventListener('click', e => window.__pickerClicks.push(e.isTrusted));
            }
            return {tag: label.tagName, id: label.htmlFor, control: file?.id,
                type: file?.type, accept: file?.accept, width: box.width, height: box.height,
                siblingHeight: neighbor.getBoundingClientRect().height,
                colorsMatch: getComputedStyle(label).backgroundColor === getComputedStyle(neighbor).backgroundColor,
                fileDisplay: file && getComputedStyle(file).display, fileWidth: rect?.width,
                fileHeight: rect?.height};
        }""")
        assert layout["tag"] == "LABEL" and layout["id"] and layout["id"] == layout["control"], layout
        assert (layout["type"], layout["accept"]) == ("file", "image/*"), layout
        assert min(layout["width"], layout["height"]) >= 44, layout
        assert layout["siblingHeight"] == layout["height"] and layout["colorsMatch"], layout
        assert layout["fileDisplay"] != "none" and min(layout["fileWidth"], layout["fileHeight"]) >= 1, layout
        with page.expect_file_chooser() as chooser:
            label.tap()  # real touch hit-testing, not label.click() or input.set_files()
        assert chooser.value.element.get_attribute("id") == layout["id"]
        assert page.evaluate("window.__pickerClicks") == [True], "expected exactly one trusted label activation"


def _geometry(page):
    return page.evaluate(r"""() => {
        const t = window.__inputTerm;
        const root = document.documentElement;
        const s = t.element.querySelector('.xterm-screen').getBoundingClientRect();
        const stage = t.element.closest('.ws-term-stage');
        const r = stage.getBoundingClientRect();
        const padding = getComputedStyle(stage);
        return {rows: t.rows, cols: t.cols, hostWidth: r.width,
            overX: root.scrollWidth - root.clientWidth, overY: root.scrollHeight - root.clientHeight,
            outR: s.right - (r.right - parseFloat(padding.paddingRight)),
            outB: s.bottom - (r.bottom - parseFloat(padding.paddingBottom))};
    }""")


def _size(page):
    return page.evaluate("() => [window.__inputTerm.rows, window.__inputTerm.cols]")


def test_edge_terminal_fit_follows_real_resize_without_overflow_or_flapping(edge_workspace):
    with edge_workspace() as ws:
        page = _open(ws)
        _settle(page, 300)
        initial = _size(page)
        for width, height in [(1103, 683), (1517, 873), (1270, 736), (1440, 900)]:
            before = _size(page)
            start = len(ws.frames(page))
            page.set_viewport_size({"width": width, "height": height})
            _until(page, lambda: _size(page) != before, f"new xterm geometry for {width}x{height}")
            _settle(page, 350)
            fit = _geometry(page)
            assert fit["overX"] == fit["overY"] == 0, fit
            assert max(fit["outR"], fit["outB"]) <= 0.5, fit
            dims = [fit["rows"], fit["cols"]]
            assert min(dims) > 1 and ["set_size", *dims] in _messages(ws, page, start), fit
            start = len(ws.frames(page))
            _settle(page, 350)
            assert _size(page) == dims
            assert all(f[1:3] == dims for f in _messages(ws, page, start) if f[0] == "set_size")
        assert _size(page) == initial, "same viewport did not return to its original grid"


def test_edge_fit_latches_smaller_grid_during_rapid_container_oscillation(edge_workspace):
    with edge_workspace() as ws:
        page = _open(ws)
        large = _size(page)
        stage = page.locator(f"{_MAIN} .ws-term-stage")
        width = stage.bounding_box()["width"]
        start = len(ws.frames(page))
        # Mimic a classic scrollbar changing only container width, not the window. Real
        # ResizeObserver and addon-fit run on each turn; neither is called by the test.
        sizes = stage.evaluate(r"""async (stage, width) => {
            const result = [];
            for (let i = 0; i < 10; i++) {
                stage.style.width = `${width - (i % 2 ? 0 : 24)}px`;
                await new Promise(r => setTimeout(r, 75));
                const t = window.__inputTerm;
                result.push([t.rows, t.cols]);
            }
            stage.style.removeProperty('width');
            return result;
        }""", width)
        small = sizes[0]
        assert small[1] < large[1] and sizes[:3] == [small, large, small], sizes
        assert sizes[3:] == [small] * 7, sizes
        wire = [f[1:3] for f in _messages(ws, page, start) if f[0] == "set_size"]
        assert wire[:3] == [small, large, small] and all(dims == small for dims in wire[3:]), wire
        # Even while latched, the replacement socket must report the current size to the server.
        start = len(ws.frames(page))
        page.evaluate("() => { window.__previousSocket = window.__inputSocket(); window.__previousSocket.close(); }")
        page.wait_for_function("""() => window.__inputSocket() !== window.__previousSocket
            && window.__inputSocket()?.readyState === WebSocket.OPEN""")
        _until(page, lambda: ["set_size", *small] in _messages(ws, page, start), "held grid sent after reconnect")
        assert _size(page) == small
        # An actual resize clears the latch; another wide-fit is no longer blocked.
        page.set_viewport_size({"width": 1517, "height": 900})
        _until(page, lambda: _size(page)[1] > small[1], "new wider grid after a window resize")


def _refit(page):
    with page.expect_response(
        lambda r: urlsplit(r.url).path == "/api/refit" and r.request.method == "POST"
    ) as repaint:
        page.locator("#term-refit").click()
    assert repaint.value.ok
    return repaint.value.json()


def test_edge_refit_reports_no_repaint_when_tmux_is_unavailable(edge_workspace):
    with edge_workspace() as ws:
        page = _open(ws)
        _record(ws, page, "plain")
        result = _refit(page)
        assert result.get("repainted") is False and result.get("why"), result
        page.wait_for_function("document.querySelector('#ws-toast').textContent.includes('重绘失败')")
        assert "已重绘" not in page.locator("#ws-toast").inner_text()
        _screen_has(page, _READY)


def test_edge_refit_repaints_one_live_terminal_without_duplicate_input(edge_workspace):
    with edge_workspace(use_tmux=True) as ws:
        page = _open(ws)
        received = _record(ws, page, "plain", _tmux_pane(ws, page))
        _focus(page)
        start = len(ws.frames(page))
        page.keyboard.press("x")
        _received(page, received, b"x")
        assert _stdin(ws, page, start) == ["x"]
        _screen_has(page, _READY)
        dims = _size(page)
        start = len(ws.frames(page))
        result = _refit(page)
        assert result.get("repainted") is True, result
        _until(page, lambda: _READY in _stdout(ws, page, start), "fresh tmux repaint output containing the marker")
        _screen_has(page, _READY)
        assert _size(page) == dims and min(dims) > 1
        assert ["set_size", *dims] in _messages(ws, page, start)
        assert page.locator(_SCREEN).count() == page.locator(_TEXTAREA).count() == 1
        assert page.evaluate("window.__inputTerm.unicode.activeVersion") == "11"
        _focus(page)
        page.keyboard.press("y")
        _received(page, received, b"xy")
        assert _stdin(ws, page, start) == ["y"]


def test_edge_reconnect_replays_trimmed_mouse_and_bracket_modes(edge_workspace):
    # A bare application controls both modes in the outer PTY. Tmux does not forward its pane's
    # bracket-paste mode to the browser; the separate tmux tests assert that path's actual bytes.
    with edge_workspace() as ws:
        page = _open(ws)
        received = _record(ws, page, "replay")
        mode = "() => [window.__inputTerm.modes.mouseTrackingMode, window.__inputTerm.buffer.active.type, " \
               "window.__inputTerm.modes.bracketedPasteMode]"
        assert page.evaluate(mode) == ["drag", "alternate", True]
        dims = _size(page)
        _focus(page)
        start = len(ws.frames(page))
        page.keyboard.press("g")
        _screen_has(page, _LATEST)
        assert len(_stdout(ws, page, start)) >= int(_REPLAY_LIMIT * 1.6), "original mode setup was not evicted"
        assert received.read_bytes() == b"g"
        page.reload(wait_until="domcontentloaded")  # new xterm instance and real /ws to the same PTY
        _ready(page)
        _screen_has(page, _LATEST)
        replay = _stdout(ws, page, 0)
        assert _READY not in replay and 0 < len(replay) <= _REPLAY_LIMIT + 1024
        assert _size(page) == dims, "not a same-size reconnect"
        assert page.evaluate(mode) == ["drag", "alternate", True]
        _focus(page)
        row, col = 5, 6
        x, y = page.locator(_SCREEN).evaluate(r"""(el, [row, col]) => {
            const r = el.getBoundingClientRect(), t = window.__inputTerm;
            return [r.left + (col - 0.5) * r.width / t.cols, r.top + (row - 0.5) * r.height / t.rows];
        }""", [row, col])
        start = len(ws.frames(page))
        page.mouse.click(x, y)
        click = [f"\x1b[<0;{col};{row}M", f"\x1b[<0;{col};{row}m"]
        assert _paste_event(page, _PASTE)
        wrapped = "\x1b[200~" + _PASTE.replace("\n", "\r") + "\x1b[201~"
        _received(page, received, ("g" + "".join(click) + wrapped).encode())
        assert [f for f in _messages(ws, page, start) if f[0] in {"stdin", "paste"}] == [
            *(["stdin", seq] for seq in click), ["paste", _PASTE], ["stdin", wrapped],
        ]
        returned = _messages(ws, page, start, direction="received")
        assert [f for f in returned if f[0] == "paste_local"] == [["paste_local"]]
