"""Independent shell, tmux strip, terminal links and math in real Microsoft Edge."""

import hashlib
import hmac
import json
import re
import shlex
import stat
import time
import unicodedata
from urllib.parse import urlsplit


_MAIN = "#terminal-main-viewport"
_SYS = "#terminal-sys-viewport"
_DRAWER = "#sys-shell-drawer"

# Observe the live xterm buffers/geometry and the dialog's document-level Escape listener.
# Forward every native call unchanged; never inject terminal output into the renderer.
_TERMINAL_PROBE = r"""(() => {
    const terms = window.__suiteTerms = {};
    let Terminal;
    Object.defineProperty(window, 'Terminal', {
        configurable: true,
        get: () => Terminal,
        set(ctor) {
            Terminal = typeof ctor !== 'function' ? ctor : new Proxy(ctor, {
                construct(target, args, newTarget) {
                    const term = Reflect.construct(target, args, newTarget);
                    const open = term.open;
                    term.open = function (element) {
                        const result = Reflect.apply(open, this, arguments);
                        const channel = element.closest('[data-channel]')?.dataset.channel;
                        if (channel) terms[channel] = this;
                        return result;
                    };
                    return term;
                },
            });
        },
    });
    function lines(term) {
        const buffer = term.buffer.active;
        return Array.from({length: term.rows}, (_, i) =>
            buffer.getLine(buffer.viewportY + i)?.translateToString(true) ?? '');
    }
    window.__suiteScreen = channel => terms[channel] ? lines(terms[channel]).join('\n') : '';
    window.__suiteCell = (text, end = false) => {
        const term = terms.main;
        const screen = lines(term);
        const row = screen.findIndex(line => line.includes(text));
        if (row < 0) return null;
        const column = screen[row].indexOf(text) + (end ? text.length : 0);
        const box = term.element.querySelector('.xterm-screen').getBoundingClientRect();
        return [box.left + (column + .2) * box.width / term.cols, box.top + (row + .5) * box.height / term.rows];
    };
})();"""


def _open(ws):
    page = ws.open_page(path=None)
    page.add_init_script(_TERMINAL_PROBE)
    page.goto(ws.url + "/", wait_until="domcontentloaded")
    _connected(page)
    return page


def _connected(page):
    # The shell has no status badge since the 1:1 UI restore; wait for the live terminal socket instead.
    page.locator(f"{_MAIN} .xterm-screen").wait_for(state="visible", timeout=12_000)
    page.wait_for_function("""() => window.__edgeSockets.some(s => new URL(s.url).pathname === '/ws' && s.readyState === 1)
        && window.__edgeFrames.some(f => f.direction === 'received' && new URL(f.url).pathname === '/ws'
            && JSON.parse(f.data)[0] === 'stdout')""", timeout=12_000)


def _path_is(response, path):
    return urlsplit(response.url).path == path


def _shell_command(page, view, command):
    page.locator(f"{view} .xterm-screen").click(position={"x": 3, "y": 3})
    page.keyboard.insert_text(command)
    page.keyboard.press("Enter")


def _screen_has(page, text, channel="main"):
    page.wait_for_function("([ch, text]) => window.__suiteScreen(ch).includes(text)", arg=[channel, text])


def _cell(page, text, *, end=False):
    _screen_has(page, text)
    point = page.evaluate("([text, end]) => window.__suiteCell(text, end)", [text, end])
    assert point is not None, text
    return point


def _signed_panel(ws, page, pid):
    from playwright.sync_api import expect

    keyfile = ws.state / "systerm-panel.key"
    assert stat.S_IMODE(keyfile.stat().st_mode) == 0o600
    key = keyfile.read_bytes().strip()
    timestamp = str(int(time.time()))
    body = json.dumps({"action": "open", "client_pid": pid}).encode()
    signature = hmac.new(key, timestamp.encode() + b"\n" + body, hashlib.sha256).hexdigest()
    headers = {"X-Systerm-Panel-Ts": timestamp, "X-Systerm-Panel-Sig": signature}
    url = ws.url + "/api/systerm/panel"
    # The API client is loopback-only, like the local claude-select hook, not a browser forgery.
    bad = page.request.post(url, data=body, headers={**headers, "X-Systerm-Panel-Sig": "0" * 64})
    assert (bad.status, bad.json()) == (403, {"ok": False, "delivered": 0, "error": "signature_invalid"})
    expect(page.locator(_DRAWER)).to_be_hidden()
    accepted = page.request.post(url, data=body, headers=headers)
    assert (accepted.status, accepted.json()) == (200, {"ok": True, "delivered": 1})
    expect(page.locator(_DRAWER)).to_be_visible()
    assert any(
        frame["direction"] == "received" and urlsplit(frame["url"]).path == "/ws"
        and json.loads(frame["data"])[:2] == ["panel", "open"]
        for frame in ws.frames(page) if frame["data"].startswith("[")
    )
    replay = page.request.post(url, data=body, headers=headers)
    assert (replay.status, replay.json()) == (403, {"ok": False, "delivered": 0, "error": "replayed"})


def test_edge_independent_shell_resize_maximize_and_signed_panel(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        page = _open(ws)
        drawer, toggle = page.locator(_DRAWER), page.locator("#sys-shell-toggle")
        expect(drawer).to_be_hidden()
        _shell_command(page, _MAIN, "printf 'MAIN_%s=%s\\n' PID \"$$\"")
        page.wait_for_function(r"/MAIN_PID=\d+/.test(window.__suiteScreen('main'))")
        pid = int(re.search(r"MAIN_PID=(\d+)", page.evaluate("window.__suiteScreen('main')"))[1])
        _signed_panel(ws, page, pid)
        expect(toggle).to_have_attribute("aria-expanded", "true")
        expect(page.locator(_MAIN)).to_be_visible()
        _shell_command(page, _SYS, "printf 'SYS_%s\\n' COMMAND_EXECUTED")
        _screen_has(page, "SYS_COMMAND_EXECUTED", "sys")
        assert "SYS_COMMAND_EXECUTED" not in page.evaluate("window.__suiteScreen('main')")

        height = drawer.bounding_box()["height"]
        grip = page.locator("#systermgrip").bounding_box()
        x, y = grip["x"] + grip["width"] / 2, grip["y"] + grip["height"] / 2
        assert page.evaluate("([x,y]) => document.elementFromPoint(x,y)?.id", [x, y]) == "systermgrip"
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x, y - 85, steps=6)
        page.mouse.up()
        resized = drawer.bounding_box()["height"]
        assert abs(resized - height - 85) <= 2, (height, resized)
        maximize = page.locator("#systermmax")
        maximize.click()
        expect(maximize).to_have_attribute("aria-pressed", "true")
        expect(page.locator(_MAIN)).to_be_hidden()
        expect(page.locator("#systermgrip")).to_be_hidden()
        assert drawer.bounding_box()["height"] > resized + 100
        maximize.click()
        expect(page.locator(_MAIN)).to_be_visible()
        assert abs(drawer.bounding_box()["height"] - resized) <= 1
        page.locator("#sys-shell-close").click()
        expect(drawer).to_be_hidden()
        expect(toggle).to_have_attribute("aria-expanded", "false")
        toggle.click()
        expect(drawer).to_be_visible()
        _screen_has(page, "SYS_COMMAND_EXECUTED", "sys")
        toggle.click()
        expect(drawer).to_be_hidden()


def test_edge_independent_shell_mobile_takes_over_terminal_pane(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        page = ws.open_mobile_page()
        _connected(page)
        drawer, main = page.locator(_DRAWER), page.locator(_MAIN)
        original = main.bounding_box()
        assert original and original["height"] > 400
        page.locator("#sys-shell-toggle").tap()
        expect(drawer).to_be_visible()
        expect(main).to_be_hidden()
        expect(page.locator("#systermgrip")).to_be_hidden()
        bounds = drawer.bounding_box()
        assert abs(bounds["width"] - original["width"]) <= 1
        assert abs(bounds["height"] - original["height"]) <= 1
        page.wait_for_function("window.__edgeSockets.some(s => new URL(s.url).pathname === '/ws/sys' && s.readyState === 1)")
        page.locator("#sys-shell-close").tap()
        expect(drawer).to_be_hidden()
        expect(main).to_be_visible()


def _active_window(ws):
    return int(ws.tmux("display-message", "-p", "-t", "=code:", "#{window_index}").stdout.strip())


def test_edge_winstrip_switches_real_windows_and_suppresses_touch_drag(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(use_tmux=True) as ws:
        # A wide touch device exposes the horizontal strip rather than the narrow-screen menu alone.
        page = ws.open_mobile_page((980, 850))
        _connected(page)
        strip = page.locator("#winstrip")
        expect(strip.locator("[data-win-index]").first).to_be_visible(timeout=10000)
        names = [f"fixture-window-{i:02d}" for i in range(12)]
        indices = [int(ws.tmux("new-window", "-d", "-t", "=code:", "-n", name, "-P", "-F", "#{window_index}", "/bin/sh").stdout)
                   for name in names]
        first, second = indices[:2]

        def window(index, in_menu=False):
            root = page.locator("#winstrip-menu") if in_menu else strip
            return root.locator(f"[data-win-index='{index}']")

        expect(window(first).locator(".wt-idx")).to_have_text(str(first), timeout=12000)
        expect(window(first).locator(".wt-title")).to_have_text(names[0], timeout=12000)
        with page.expect_response(lambda res: _path_is(res, "/api/tmux/select")) as selected:
            window(first).click()
        assert selected.value.request.post_data_json == {"i": first}
        assert selected.value.ok and selected.value.json()["ok"] and _active_window(ws) == first
        expect(window(first)).to_have_class(re.compile(r"\bis-active\b"))

        assert strip.evaluate("el => el.scrollWidth > el.clientWidth")
        requests = []
        page.on("request", lambda req: requests.append(req.post_data_json) if _path_is(req, "/api/tmux/select") else None)
        # Trusted touch input. Observe the gesture reaching the right button, and require the
        # strip to scroll; an unchanged window alone could mean we dragged the wrong element.
        window(second).evaluate("""button => {
            window.__stripDown = null;
            button.addEventListener('pointerdown', e => { window.__stripDown = [e.isTrusted, e.pointerType]; }, {once:true});
        }""")
        box = window(second).bounding_box()
        x, y = round(box["x"] + box["width"] / 2), round(box["y"] + box["height"] / 2)
        assert page.evaluate("([x,y,i]) => document.elementFromPoint(x,y)?.dataset.winIndex === String(i)", [x, y, second])
        left = strip.evaluate("el => el.scrollLeft")
        cdp = page.context.new_cdp_session(page)
        try:
            cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
            for delta in range(12, 109, 12):
                cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x - delta, "y": y}]})
            cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        finally:
            cdp.detach()
        page.wait_for_function("left => document.querySelector('#winstrip').scrollLeft > left + 24", arg=left)
        assert page.evaluate("window.__stripDown") == [True, "touch"]
        assert requests == [] and _active_window(ws) == first

        # Replay a compatibility click immediately after a touch release with >8px slop,
        # without relying on Chromium to synthesize a click for a scroll it already canceled.
        suppressed = window(second).evaluate("""button => {
            const p = {bubbles:true, pointerType:'touch', pointerId:91};
            button.dispatchEvent(new PointerEvent('pointerdown', {...p, clientX:40}));
            button.dispatchEvent(new PointerEvent('pointerup', {...p, clientX:52}));
            return !button.dispatchEvent(new MouseEvent('click', {bubbles:true, cancelable:true, detail:1}));
        }""")
        assert suppressed and requests == [] and _active_window(ws) == first

        menu, trigger = page.locator("#winstrip-menu"), page.locator("#winstrip-trigger")
        expect(menu).to_be_hidden()
        trigger.tap()
        expect(trigger).to_have_attribute("aria-expanded", "true")
        expect(menu).to_be_visible()
        with page.expect_response(lambda res: _path_is(res, "/api/tmux/select")) as chosen:
            window(second, in_menu=True).tap()
        assert chosen.value.request.post_data_json == {"i": second}
        assert chosen.value.ok and chosen.value.json()["ok"] and _active_window(ws) == second
        expect(menu).to_be_hidden()
        expect(trigger).to_have_attribute("aria-expanded", "false")
        expect(window(second)).to_have_class(re.compile(r"\bis-active\b"))


def test_edge_winstrip_stacked_index_mode_and_two_line_title_fit_desktop_and_mobile(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(use_tmux=True) as ws:
        # 1. Desktop (1440x900, files hidden): open first so =code tmux session is live.
        dpage = ws.open_page((1440, 900))
        expect(dpage.locator("#terminal-main-viewport .xterm")).to_be_visible(timeout=10000)
        dpage.evaluate("() => { document.body.classList.add('files-off'); window.dispatchEvent(new Event('resize')); }")
        expect(dpage.locator("#winstrip [data-win-index]").first).to_be_visible(timeout=10000)

        long_title = "locachy-shutdown-sequence"
        win_idx = int(
            ws.tmux(
                "new-window", "-d", "-t", "=code:", "-n", long_title,
                "-P", "-F", "#{window_index}", "/bin/sh",
            ).stdout
        )
        ws.tmux("set-window-option", "-t", f"=code:{win_idx}", "@proj", str(ws.root))
        ws.tmux("select-window", "-t", f"=code:{win_idx}")

        measure_js = """sel => {
            const btn = document.querySelector(sel);
            if (!btn) return null;
            const br = btn.getBoundingClientRect();
            const lead = btn.querySelector('.wt-lead');
            const idx = btn.querySelector('.wt-idx');
            const mode = btn.querySelector('.wt-mode');
            const title = btn.querySelector('.wt-title');
            const lines = [...btn.querySelectorAll('.wt-line')];
            if (!lead || !idx || !mode || !title || !lines.length) return null;
            const lr = lead.getBoundingClientRect();
            const ir = idx.getBoundingClientRect();
            const mr = mode.getBoundingClientRect();
            const tr = title.getBoundingClientRect();
            const bcs = getComputedStyle(btn);
            const lcs = getComputedStyle(lead);
            const mcs = getComputedStyle(mode);
            return {
                btnH: Math.round(br.height * 10) / 10,
                btnW: Math.round(br.width * 10) / 10,
                radius: bcs.borderTopLeftRadius,
                btnBg: bcs.backgroundColor,
                leadBorderRightWidth: lcs.borderRightWidth,
                pillBg: mcs.backgroundColor,
                pillFg: mcs.color,
                btnTop: Math.round(br.top * 10) / 10, btnBottom: Math.round(br.bottom * 10) / 10,
                idxTop: Math.round(ir.top * 10) / 10, idxBottom: Math.round(ir.bottom * 10) / 10,
                idxH: Math.round(ir.height * 10) / 10, idxText: idx.textContent,
                modeTop: Math.round(mr.top * 10) / 10, modeBottom: Math.round(mr.bottom * 10) / 10,
                modeH: Math.round(mr.height * 10) / 10, modeText: mode.textContent,
                leadRight: Math.round(lr.right * 10) / 10,
                titleLeft: Math.round(tr.left * 10) / 10, titleTop: Math.round(tr.top * 10) / 10, titleBottom: Math.round(tr.bottom * 10) / 10,
                titleH: Math.round(tr.height * 10) / 10,
                rightGap: Math.round((br.right - tr.right) * 10) / 10,
                lineTexts: lines.map(l => l.textContent),
                hitIsButton: document.elementFromPoint(br.left + br.width / 2, br.top + br.height / 2) === btn,
            };
        }"""

        dtab = dpage.locator(f"#winstrip [data-win-index='{win_idx}']")
        expect(dtab).to_be_visible(timeout=12000)
        expect(dtab.locator(".wt-mode")).to_have_text("UCP", timeout=12000)
        dm = dpage.evaluate(measure_js, f"#winstrip [data-win-index='{win_idx}']")
        assert dm is not None
        assert dm["btnH"] == 26.0 and dm["radius"] == "6px", dm
        assert dm["leadBorderRightWidth"] == "1px", dm
        assert dm["pillBg"] not in ("", "rgba(0, 0, 0, 0)", "transparent") and dm["pillBg"] != dm["btnBg"], dm
        assert dm["idxText"] == str(win_idx) and dm["modeText"] == "UCP", dm
        assert dm["lineTexts"] == ["locachy-shutdown-", "sequence"], dm
        assert dm["btnTop"] - 0.5 <= dm["idxTop"] and dm["idxBottom"] <= dm["modeTop"] + 0.5, dm
        assert dm["modeBottom"] <= dm["btnBottom"] + 0.5, dm
        assert dm["modeH"] < dm["idxH"] - 1.5, dm
        assert dm["leadRight"] <= dm["titleLeft"] + 0.5, dm
        assert dm["btnTop"] - 0.5 <= dm["titleTop"] and dm["titleBottom"] <= dm["btnBottom"] + 0.5, dm
        assert dm["rightGap"] <= 8.0, dm
        assert dm["hitIsButton"] is True, dm

        # 2. Mobile 390px with 1 project window: compact 2-row chip fits inside #winstrip at 44px height.
        mpage = ws.open_mobile_page((390, 844))
        mtab = mpage.locator(f"#winstrip [data-win-index='{win_idx}']")
        expect(mtab).to_be_visible(timeout=12000)
        expect(mtab.locator(".wt-mode")).to_have_text("UCP", timeout=12000)
        ms = mpage.evaluate(measure_js, f"#winstrip [data-win-index='{win_idx}']")
        assert ms is not None
        assert ms["btnH"] == 44.0 and ms["radius"] == "10px", ms
        assert ms["idxText"] == str(win_idx) and ms["modeText"] == "UCP", ms
        assert len(ms["lineTexts"]) == 2, ms
        assert ms["btnTop"] - 0.5 <= ms["idxTop"] and ms["idxBottom"] <= ms["modeTop"] + 0.5, ms
        assert ms["modeBottom"] <= ms["btnBottom"] + 0.5, ms
        assert ms["modeH"] < ms["idxH"] - 1.5, ms
        assert ms["leadRight"] <= ms["titleLeft"] + 0.5, ms
        assert ms["btnTop"] - 0.5 <= ms["titleTop"] and ms["titleBottom"] <= ms["btnBottom"] + 0.5, ms
        assert ms["rightGap"] <= 9.0, ms
        assert ms["hitIsButton"] is True, ms

        # 3. Mobile 390px with 2+ project windows: folds to #winstrip-trigger at 44px with stacked idx/mode + 2-line title.
        extra_idx = int(
            ws.tmux(
                "new-window", "-d", "-t", "=code:", "-n", "第二个长标题窗口用来触发手机端折叠按钮",
                "-P", "-F", "#{window_index}", "/bin/sh",
            ).stdout
        )
        ws.tmux("set-window-option", "-t", f"=code:{extra_idx}", "@tool", "direct-claude")
        expect(mpage.locator("#winstrip-trigger")).to_be_visible(timeout=12000)
        expect(mpage.locator("#winstrip-trigger .wt-mode")).to_have_text("UCP", timeout=12000)
        mm = mpage.evaluate(measure_js, "#winstrip-trigger")
        assert mm is not None
        assert mm["btnH"] == 44.0 and mm["radius"] == "10px", mm
        assert mm["idxText"] == str(win_idx) and mm["modeText"] == "UCP", mm
        assert len(mm["lineTexts"]) == 2, mm
        assert mm["btnTop"] - 0.5 <= mm["idxTop"] and mm["idxBottom"] <= mm["modeTop"] + 0.5, mm
        assert mm["modeBottom"] <= mm["btnBottom"] + 0.5, mm
        assert mm["modeH"] < mm["idxH"] - 1.5, mm
        assert mm["leadRight"] <= mm["titleLeft"] + 0.5, mm
        assert mm["btnTop"] - 0.5 <= mm["titleTop"] and mm["titleBottom"] <= mm["btnBottom"] + 0.5, mm
        assert mm["hitIsButton"] is True, mm

        # 4. Outer chips stay uniform by state (active green, inactive neutral, no mode stroke) while inner .wt-mode pills use per-mode colors.
        dextra = dpage.locator(f"#winstrip [data-win-index='{extra_idx}']")
        expect(dextra).to_be_visible(timeout=12000)
        expect(dextra.locator(".wt-mode")).to_have_text("直连", timeout=12000)
        de = dpage.evaluate(measure_js, f"#winstrip [data-win-index='{extra_idx}']")
        assert de is not None
        assert dm["btnBg"] == "rgb(34, 221, 102)", dm
        assert de["btnBg"] == "rgb(68, 68, 68)", de
        assert de["pillFg"] != dm["pillFg"] and de["pillBg"] != dm["pillBg"], (dm, de)


def _external_fixture(handler):
    payload = b"<!doctype html><title>Isolated terminal-link destination</title>"
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(payload)))
    handler.end_headers()
    handler.wfile.write(payload)


def test_edge_terminal_osc8_file_links_missing_and_external_schemes(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(stub=_external_fixture) as ws:
        (ws.docs / "osc-fixture.txt").write_text("OSC 8 preview content\n", encoding="utf-8")
        (ws.docs / "line-fixture.txt").write_text("first line\nfile path preview content\n", encoding="utf-8")
        external = ws.stub_url + "/external"
        cases = [((ws.docs / "osc-fixture.txt").as_uri(), "OSC8_DOC"),
                 (f"{ws.docs / 'line-fixture.txt'}:2", "LOCAL_PATH"),
                 (str(ws.docs / "missing.txt"), "MISSING_PATH"),
                 ("javascript:window.__unsafeLink=1", "DENY_SCHEME")]
        fixture = ws.root / "terminal-links.txt"
        osc_links = "".join(f"\x1b]8;;{uri}\x1b\\{label}\x1b]8;;\x1b\\\n" for uri, label in cases)
        fixture.write_bytes((osc_links + external + "\n").encode())
        page = _open(ws)
        _shell_command(page, _MAIN, f"/bin/cat {shlex.quote(str(fixture))}")
        _screen_has(page, external)
        start = len(ws.frames(page))
        title = page.locator("[data-role='preview-title']")
        for label, name, body in [("OSC8_DOC", "osc-fixture.txt", {"uri": cases[0][0]}),
                                  ("LOCAL_PATH", "line-fixture.txt", {"path": cases[1][0]})]:
            with page.expect_response(lambda res: _path_is(res, "/api/term/file")) as resolved:
                page.mouse.click(*_cell(page, label))
            assert resolved.value.ok and resolved.value.request.post_data_json == body
            assert resolved.value.json()["rel"] == name
            if label == "LOCAL_PATH":
                assert resolved.value.json()["line"] == 2
            expect(title).to_have_text(name)
            expect(page.locator("#preview-pane")).to_contain_text("preview content")

        with page.expect_response(lambda res: _path_is(res, "/api/term/file")) as missing:
            page.mouse.click(*_cell(page, "MISSING_PATH"))
        assert missing.value.status == 403 and missing.value.json()["detail"]
        expect(page.locator("#ws-toast")).to_have_text(missing.value.json()["detail"])
        expect(title).to_have_text("line-fixture.txt")
        with page.context.expect_page() as browser_tab:
            page.mouse.click(*_cell(page, external))
        tab = browser_tab.value
        try:
            tab.wait_for_url(external)
            expect(tab).to_have_title("Isolated terminal-link destination")
            assert tab.evaluate("window.opener === null")
        finally:
            tab.close()
        requests = []
        page.on("request", lambda req: requests.append(req.url) if _path_is(req, "/api/term/file") else None)
        page.mouse.click(*_cell(page, "DENY_SCHEME"))
        expect(page.locator("#ws-toast")).to_have_text("不支持打开此链接")
        assert page.evaluate("window.__unsafeLink") is None
        assert page.url == ws.url + "/" and page.context.pages == [page] and not requests
        terminal_clicks = [frame for frame in ws.frames(page)[start:]
                           if frame["direction"] == "sent" and urlsplit(frame["url"]).path == "/ws"
                           and json.loads(frame["data"])[0] == "stdin"]
        assert terminal_clicks == []
        expect(title).to_have_text("line-fixture.txt")


# The answer as Claude Code shows it (emphasis ate the stars) and as the transcript stores it.
_OVERLAY_SCREEN = (
    "The quantity $a_1 + b_1$ is the first pair here.\n"
    "\n"
    "  $$E=mc^2$$\n"
    "\n"
    "Stars got eaten here: $abc + d + e + f$ in this line.\n"
    "Too tall for one row: $\\dfrac{\\dfrac{a}{b}}{\\dfrac{c}{d}}$ rescued by reflow.\n"
    "\n"
    "\n"
    "│ Table cell too tall: $\\dfrac{\\dfrac{a}{b}}{\\dfrac{c}{d}}$ stays marked │ $\\frac{a}{b}$ │\n"
    "\n"
    "14 +  $a_1 + b_1$ , copied into a diff\n"
)
_OVERLAY_SOURCE = (
    "The quantity $a_1 + b_1$ is the first pair here.\n\n"
    "$$E=mc^2$$\n\n"
    "Stars got eaten here: $a*b*c + d + e + f$ in this line.\n"
    "Too tall for one row: $\\dfrac{\\dfrac{a}{b}}{\\dfrac{c}{d}}$ rescued by reflow.\n\n"
    "| Table cell too tall: $\\dfrac{\\dfrac{a}{b}}{\\dfrac{c}{d}}$ stays marked | $\\frac{a}{b}$ |"
)

_OVERLAY_BOXES = r"""() => {
    const term = window.__suiteTerms.main;
    const screen = term.element.querySelector('.xterm-screen');
    const r = screen.getBoundingClientRect();
    const cw = r.width / term.cols, ch = r.height / term.rows;
    const buffer = term.buffer.active;
    const lines = Array.from({length: term.rows}, (_, i) => buffer.getLine(buffer.viewportY + i)?.translateToString(true) ?? '');
    const layer = screen.querySelector('.ws-math-layer');
    const boxes = [...(layer?.querySelectorAll('.ws-math-inplace, .ws-math-mark') ?? [])].map((el) => {
        const er = el.getBoundingClientRect();
        return {
            cls: el.className, left: er.left - r.left, top: er.top - r.top,
            width: er.width, height: er.height,
            styleTop: el.style.top, styleTransform: el.style.transform,
            katex: !!el.querySelector('.katex'), error: !!el.querySelector('.katex-error'),
            mathml: !!el.querySelector('.katex-mathml'),
            transform: el.querySelector('.ws-math-inplace-body')?.style.transform ?? '',
            body: (() => {
                const b = el.querySelector('.ws-math-inplace-body');
                if (!b) return null;
                const br = b.getBoundingClientRect();
                return {left: br.left - r.left, width: br.width};
            })(),
        };
    });
    return {cw, ch, lines, boxes, held: layer?.classList.contains('is-held') ?? null,
            pointer: layer ? getComputedStyle(layer).pointerEvents : null};
}"""


def _expected_box(state, text):
    row = next(i for i, line in enumerate(state["lines"]) if text in line)
    col = state["lines"][row].index(text)
    return col * state["cw"], row * state["ch"], len(text) * state["cw"]


# Display blocks as Claude Code 2.1.337 draws `\[ ... \]` (measured): the brackets lose their backslash,
# a lone `=` line is taken for a heading underline and leaves a blank row, and two `}_{` in one block
# pair up as emphasis and vanish.
_DISPLAY_SCREEN = (
    "  然后定义模型对反证的响应：\n"
    "\n"
    "  [\n"
    "  \\Delta_{\\mathrm{evidence}}\n"
    "\n"
    "  s(B,Y_A)-s(A,Y_A)\n"
    "  ]\n"
    "\n"
    "  也就是说：保持候选答案完全相同。\n"
    "\n"
    "  那么：\n"
    "\n"
    "  [\n"
    "  \\underbrace{H(\\bar p)}_{\\text{混合分布的不确定性}}\n"
    "\n"
    "  \\underbrace{\\mathbb E_S[H(p_S)]}{\\text{单次预测内部的不确定性}}\n"
    "  +\n"
    "  \\underbrace{I(Y;S)}{\\text{预测对等价表达的依赖}}\n"
    "  ]\n"
    "\n"
    "  右边最后一项也就是广义 Jensen–Shannon divergence。\n"
)
_DISPLAY_SOURCE = (
    "然后定义模型对反证的响应：\n\n\\[\n\\Delta_{\\mathrm{evidence}}\n=\ns(B,Y_A)-s(A,Y_A)\n\\]\n\n"
    "也就是说：保持候选答案完全相同。\n\n那么：\n\n"
    "\\[\n\\underbrace{H(\\bar p)}_{\\text{混合分布的不确定性}}\n=\n"
    "\\underbrace{\\mathbb E_S[H(p_S)]}_{\\text{单次预测内部的不确定性}}\n+\n"
    "\\underbrace{I(Y;S)}_{\\text{预测对等价表达的依赖}}\n\\]\n\n"
    "右边最后一项也就是广义 Jensen–Shannon divergence。"
)


def _display_width(line):
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in line.rstrip())


def test_edge_term_math_inplace_display_blocks_cover_every_row(edge_workspace):
    with edge_workspace() as ws:
        page = _open(ws)
        page.route("**/api/term/math", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"session": True, "sid": "fixture", "stamp": "st-d", "unchanged": False,
                             "messages": [_DISPLAY_SOURCE]})))
        fixture = ws.root / "display-math.txt"
        fixture.write_text(_DISPLAY_SCREEN, encoding="utf-8")
        # Cleared first, so the rows around the blocks are the answer's own, as in Claude Code.
        _shell_command(page, _MAIN, f"clear; /bin/cat {shlex.quote(str(fixture))}")
        _screen_has(page, "Jensen–Shannon divergence")
        page.wait_for_function("() => document.querySelectorAll('.ws-math-layer .is-display').length === 2"
                               " && !document.querySelector('.ws-math-layer .ws-math-mark')", timeout=8000)
        # The first fit is measured in a fallback face; once KaTeX's fonts are in, the overlay measures
        # again and each formula settles at least half its rendered width from its cover's left edge.
        page.wait_for_function("""() => document.fonts.status === 'loaded'
            && [...document.querySelectorAll('.ws-math-layer .is-display .ws-math-inplace-body')]
                .every((b) => parseFloat(b.style.left) >= b.getBoundingClientRect().width / 2 - 1)""", timeout=8000)
        state = page.evaluate(_OVERLAY_BOXES)
        cols = page.evaluate("window.__suiteTerms.main.cols")
        covers = sorted((b for b in state["boxes"] if " is-display" in b["cls"]), key=lambda b: b["top"])
        assert all(b["katex"] and not b["error"] for b in covers), covers
        lines = state["lines"]
        # Each block's cover starts on its `[` row and reaches at least its `]` row (blank rows inside
        # included), from the bracket's column out to the right edge, at a readable scale.
        opens = [i for i, line in enumerate(lines) if line.strip() == "["]
        closes = [i for i, line in enumerate(lines) if line.strip() == "]"]
        assert len(opens) == len(closes) == 2, lines
        for box, first, last in zip(covers, opens, closes):
            col = lines[first].index("[")
            assert box["top"] <= first * state["ch"] + 0.5, (box, first)
            assert box["top"] + box["height"] >= (last + 1) * state["ch"] - 0.5, (box, last)
            assert abs(box["left"] - col * state["cw"]) < 0.5, box
            assert abs(box["width"] - (cols - col) * state["cw"]) < 0.5, box
            scale = float(re.search(r"scale\(([\d.]+)\)", box["transform"]).group(1))
            assert scale >= 0.8, box
        # On this wide terminal each formula sits under the text around it, not in the middle of the
        # empty right side: its centre is no further from the block's column than half the widest prose
        # row (or half its own width when it is wider), well short of the cover's middle.
        widest = max(_display_width(line) for line in _DISPLAY_SCREEN.splitlines()
                     if line.strip() and line.strip() not in "[]+" and "\\" not in line)
        for box in covers:
            col = box["left"] / state["cw"]
            centre = box["body"]["left"] + box["body"]["width"] / 2 - box["left"]
            limit = max((widest - col) * state["cw"] / 2, box["body"]["width"] / 2) + 1
            assert box["body"]["width"] / 2 - 1 <= centre <= limit, (box, widest)
            assert limit < box["width"] / 2, "the terminal is wide enough for the check to mean something"
        # Nothing outside the blocks is covered: the prose rows between them stay visible.
        prose = next(i for i, line in enumerate(lines) if "也就是说" in line)
        assert all(not (b["top"] <= prose * state["ch"] < b["top"] + b["height"]) for b in covers), covers


_SETTLED = """() => document.fonts.status === 'loaded'
    && document.querySelectorAll('.ws-math-layer .is-display').length === 2
    && [...document.querySelectorAll('.ws-math-layer .is-display .ws-math-inplace-body')]
        .every((b) => parseFloat(b.style.left) >= b.getBoundingClientRect().width / 2 - 1)"""


def test_edge_term_math_inplace_scroll_moves_drawings_without_hiding_them(edge_workspace):
    with edge_workspace() as ws:
        page = _open(ws)
        page.route("**/api/term/math", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"session": True, "sid": "fixture", "stamp": "st-s", "unchanged": False,
                             "messages": [_DISPLAY_SOURCE]})))
        fixture = ws.root / "display-math.txt"
        fixture.write_text(_DISPLAY_SCREEN, encoding="utf-8")
        # A full screen, the answer at its bottom: more output scrolls it up row by row.
        _shell_command(page, _MAIN, f"clear; seq 1 300; /bin/cat {shlex.quote(str(fixture))}")
        _screen_has(page, "Jensen–Shannon divergence")
        page.wait_for_function(_SETTLED, timeout=8000)
        page.wait_for_timeout(400)
        before = page.evaluate("""() => {
            window.__covers = [...document.querySelectorAll('.ws-math-layer .is-display')];
            window.__hidden = 0;
            window.__watch = new MutationObserver((records) => {
                for (const r of records) if (r.target.style.visibility === 'hidden') window.__hidden += 1;
            });
            for (const c of window.__covers) window.__watch.observe(c, { attributes: true, attributeFilter: ['style'] });
            const term = window.__suiteTerms.main;
            const sr = term.element.querySelector('.xterm-screen').getBoundingClientRect();
            const ch = sr.height / term.rows;
            return { tops: window.__covers.map((c) => c.getBoundingClientRect().top - sr.top),
                styleTops: window.__covers.map((c) => c.style.top),
                transforms: window.__covers.map((c) => c.style.transform),
                lefts: window.__covers.map((c) => c.querySelector('.ws-math-inplace-body').style.left), ch };
        }""")
        _shell_command(page, _MAIN, "printf 'one\\ntwo\\nthree\\nSCROLL_%s\\n' DONE")
        _screen_has(page, "SCROLL_DONE")
        page.wait_for_timeout(2000)  # past the settle and the trailing re-anchor
        after = page.evaluate("""() => {
            const sr = window.__suiteTerms.main.element.querySelector('.xterm-screen').getBoundingClientRect();
            return {
                connected: window.__covers.map((c) => c.isConnected),
                current: [...document.querySelectorAll('.ws-math-layer .is-display')].every((c, i) => c === window.__covers[i]),
                tops: window.__covers.map((c) => c.getBoundingClientRect().top - sr.top),
                styleTops: window.__covers.map((c) => c.style.top),
                transforms: window.__covers.map((c) => c.style.transform),
                lefts: window.__covers.map((c) => c.querySelector('.ws-math-inplace-body').style.left),
                hidden: window.__hidden,
            };
        }""")
        # The same two drawings, moved up by the same whole number of rows via GPU translate3d, never
        # hidden on the way, and still on the same axis.
        assert after["connected"] == [True, True] and after["current"], after
        assert before["styleTops"] == ["", ""] and after["styleTops"] == ["", ""], (before, after)
        assert all("translate3d(" in t for t in before["transforms"] + after["transforms"]), (before, after)
        moved = [(b - a) / before["ch"] for a, b in zip(before["tops"], after["tops"])]
        assert abs(moved[0] - moved[1]) < 0.02 and moved[0] <= -4 and abs(moved[0] - round(moved[0])) < 0.02, (before, after)
        assert after["hidden"] == 0, after
        assert after["lefts"] == before["lefts"], (before, after)


def test_edge_term_math_inplace_swipe_keeps_drawings_and_only_a_selection_hides_them(edge_workspace):
    with edge_workspace() as ws:
        page = _open(ws)
        page.route("**/api/term/math", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"session": True, "sid": "fixture", "stamp": "st-t", "unchanged": False,
                             "messages": [_DISPLAY_SOURCE]})))
        fixture = ws.root / "display-math.txt"
        fixture.write_text(_DISPLAY_SCREEN, encoding="utf-8")
        _shell_command(page, _MAIN, f"clear; /bin/cat {shlex.quote(str(fixture))}")
        _screen_has(page, "Jensen–Shannon divergence")
        page.wait_for_function(_SETTLED, timeout=8000)
        page.wait_for_timeout(400)
        spot = page.evaluate("""() => {
            const layer = document.querySelector('.ws-math-layer');
            window.__heldLog = [];
            window.__downs = [];
            new MutationObserver(() => window.__heldLog.push(layer.classList.contains('is-held')))
                .observe(layer, { attributes: true, attributeFilter: ['class'] });
            document.addEventListener('pointerdown', (e) => window.__downs.push(e.pointerType), true);
            const el = window.__suiteTerms.main.element;
            const r = el.querySelector('.xterm-screen').getBoundingClientRect();
            return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
        }""")
        state = """() => ({
            held: document.querySelector('.ws-math-layer').classList.contains('is-held'),
            shown: [...document.querySelectorAll('.ws-math-layer .is-display')]
                .filter((c) => c.style.visibility !== 'hidden').length,
        })"""
        shown = page.evaluate(state)["shown"]
        assert shown >= 1
        # A real touch swipe over the formulas: Edge sends touch pointer events, and the drawings stay
        # the whole way.
        cdp = page.context.new_cdp_session(page)
        x, y = spot["x"], spot["y"]
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
        for i in range(1, 9):
            cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x, "y": y - 12 * i}]})
            page.wait_for_timeout(40)
        mid = page.evaluate(state)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        page.wait_for_timeout(400)
        log = page.evaluate("() => ({ held: window.__heldLog, downs: window.__downs })")
        assert log["downs"] == ["touch"], log
        assert mid == {"held": False, "shown": shown} and True not in log["held"], (mid, log)
        # A mouse drag over the text selects: the layer gets out of the way until a plain click.
        page.mouse.move(x - 60, y)
        page.mouse.down()
        page.mouse.move(x + 60, y, steps=6)
        assert page.evaluate(state)["held"] is True
        page.mouse.up()
        page.wait_for_timeout(400)
        assert page.evaluate(state)["held"] is True
        page.mouse.click(x, y)
        page.wait_for_function("() => !document.querySelector('.ws-math-layer').classList.contains('is-held')",
                               timeout=3000)


def test_edge_term_math_inplace_overlay_renders_from_session_source(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        page = _open(ws)
        asked = []

        def term_math(route):
            since = (route.request.post_data_json or {}).get("since", "")
            asked.append(since)
            body = ({"session": True, "sid": "fixture", "stamp": "st-1", "unchanged": True, "messages": []}
                    if since == "st-1" else
                    {"session": True, "sid": "fixture", "stamp": "st-1", "unchanged": False,
                     "messages": [_OVERLAY_SOURCE]})
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

        page.route("**/api/term/math", term_math)
        fixture = ws.root / "overlay-math.txt"
        fixture.write_text(_OVERLAY_SCREEN, encoding="utf-8")
        _shell_command(page, _MAIN, f"/bin/cat {shlex.quote(str(fixture))}")
        _screen_has(page, "Stars got eaten here")
        page.wait_for_function("() => document.querySelectorAll('.ws-math-layer .ws-math-inplace').length === 4"
                               " && document.querySelectorAll('.ws-math-layer .ws-math-block').length === 1"
                               " && document.querySelectorAll('.ws-math-layer .ws-math-mark').length === 1",
                               timeout=8000)
        state = page.evaluate(_OVERLAY_BOXES)
        assert state["pointer"] == "none" and state["held"] is False
        rendered = [b for b in state["boxes"] if "ws-math-inplace" in b["cls"]]
        marked = [b for b in state["boxes"] if "ws-math-mark" in b["cls"]]
        assert all(b["katex"] and not b["error"] and not b["mathml"] for b in rendered), rendered
        assert all("scale(" in b["transform"] for b in rendered)
        assert all(b["styleTop"] == "" and "translate3d(" in b["styleTransform"] for b in state["boxes"]), state["boxes"]
        # Each box covers exactly the cells of its screen form, with inline formulas visually centred
        # inside their box (except alone inside a table cell, which left-aligns); emphasis ate the
        # stars of `a*b*c` on screen, and the source still finds it.
        for text, centered in (("$a_1 + b_1$", True), ("$\\frac{a}{b}$", False), ("$abc + d + e + f$", True)):
            left, top, width = _expected_box(state, text)
            match = next(
                (b for b in rendered if abs(b["left"] - left) < 0.5 and abs(b["top"] - top) < 0.5
                 and abs(b["width"] - width) < 0.5 and abs(b["height"] - state["ch"]) < 0.5),
                None,
            )
            assert match is not None, (text, rendered)
            if centered:
                body_center = match["body"]["left"] + match["body"]["width"] / 2
                box_center = match["left"] + match["width"] / 2
                assert abs(body_center - box_center) < 1.5, (text, match)
        # In prose with a nearby blank row, elastic reflow rescues the nested 3-story fraction into a
        # .ws-math-block without clipping; inside a boxed table cell it stays marked.
        reflow_info = page.evaluate("""() => {
            const b = document.querySelector('.ws-math-layer .ws-math-block');
            const inner = b?.querySelector('.ws-math-flow-inner');
            return b ? {
                katex: !!b.querySelector('.katex'),
                error: !!b.querySelector('.katex-error'),
                mathml: !!b.querySelector('.katex-mathml'),
                clipped: inner.getBoundingClientRect().height > b.getBoundingClientRect().height + 1,
            } : null;
        }""")
        assert reflow_info == {"katex": True, "error": False, "mathml": False, "clipped": False}, reflow_info
        table_row = next(i for i, line in enumerate(state["lines"]) if "Table cell too tall" in line)
        table_col = state["lines"][table_row].index("$\\dfrac{\\dfrac{a}{b}}{\\dfrac{c}{d}}$")
        left, top, width = table_col * state["cw"], table_row * state["ch"], len("$\\dfrac{\\dfrac{a}{b}}{\\dfrac{c}{d}}$") * state["cw"]
        assert len(marked) == 1 and abs(marked[0]["left"] - left) < 0.5 and abs(marked[0]["top"] - top) < 0.5 and abs(marked[0]["width"] - width) < 0.5, (left, top, width, marked)
        # The display formula owns its row: its box starts at its first cell. At KaTeX's own size it is
        # taller than a row, so it takes the blank row above and below instead of shrinking, and it is
        # drawn at that size, not stretched to fill the three rows.
        left, top, width = _expected_box(state, "$$E=mc^2$$")
        display = [b for b in rendered if " is-display" in b["cls"]]
        assert len(display) == 1 and abs(display[0]["left"] - left) < 0.5 and abs(display[0]["top"] - (top - state["ch"])) < 0.5 and abs(display[0]["height"] - 3 * state["ch"]) < 0.5, (left, top, display)
        assert "scale(1.21)" in display[0]["transform"], display
        assert asked == [""], "the first check carries no stamp"

        # Hovering a formula opens the card right under it; moving the mouse down to its copy button
        # (through other cells) keeps it, and the button copies the TeX source.
        page.mouse.move(*_cell(page, "$a_1 + b_1$"))
        card = page.locator(".ws-math-pop")
        expect(card).to_be_visible()
        expect(card.locator(".katex")).to_have_count(1)
        copy_box = card.get_by_role("button", name="复制 LaTeX").bounding_box()
        page.mouse.move(copy_box["x"] + copy_box["width"] / 2, copy_box["y"] + copy_box["height"] / 2, steps=12)
        expect(card).to_be_visible()
        card.get_by_role("button", name="复制 LaTeX").click()
        expect(card.get_by_role("button", name="已复制")).to_be_visible()
        assert page.evaluate("window.__edgeClipboard.writes")[-1] == "$a_1 + b_1$"

        # The layer never takes the pointer: a drag still selects the terminal text underneath. The
        # layer hides while the button is down and stays away from the selection until a plain click.
        start, end = _cell(page, "$a_1 + b_1$"), _cell(page, "$a_1 + b_1$", end=True)
        page.mouse.move(*start)
        page.mouse.down()
        page.mouse.move(*end, steps=6)
        assert page.evaluate("document.querySelector('.ws-math-layer').classList.contains('is-held')")
        page.mouse.up()
        page.wait_for_function("text => window.__suiteTerms.main.getSelection() === text", arg="$a_1 + b_1$")
        page.wait_for_timeout(500)
        assert page.evaluate("document.querySelector('.ws-math-layer').classList.contains('is-held')")
        page.mouse.click(*_cell(page, "Stars got eaten"))
        page.wait_for_function("() => !window.__suiteTerms.main.hasSelection()")
        page.wait_for_function("() => !document.querySelector('.ws-math-layer').classList.contains('is-held')")

        # A resize hides the layer, then the boxes come back on the new cell grid.
        page.set_viewport_size({"width": 1000, "height": 760})
        page.wait_for_function("() => document.querySelector('.ws-math-layer').classList.contains('is-held')")
        page.wait_for_function("() => !document.querySelector('.ws-math-layer').classList.contains('is-held')",
                               timeout=8000)
        state = page.evaluate(_OVERLAY_BOXES)
        left, top, width = _expected_box(state, "$a_1 + b_1$")
        assert any(abs(b["left"] - left) < 0.5 and abs(b["top"] - top) < 0.5 for b in state["boxes"]), state
        # Redrawn from the cached typesetting: still real KaTeX, still no parse errors.
        rendered = [b for b in state["boxes"] if "ws-math-inplace" in b["cls"]]
        assert len(rendered) == 4 and all(b["katex"] and not b["error"] for b in rendered), rendered
        # A later check (at most one per 1.5 s) sends the stamp; "unchanged" keeps the cached messages.
        page.wait_for_timeout(1600)
        _shell_command(page, _MAIN, "true")
        deadline = time.monotonic() + 8
        while "st-1" not in asked:
            assert time.monotonic() < deadline, asked
            page.wait_for_timeout(50)
        page.wait_for_timeout(300)
        assert page.evaluate("document.querySelectorAll('.ws-math-layer .ws-math-inplace').length") == 4


def test_edge_term_math_elastic_reflow_blockquote_display_and_hover(edge_workspace):
    from playwright.sync_api import expect

    bq_source = (
        "- Official solution:\n"
        "  > *After $k$ frames each station waits one ring latency time.*\n"
        "  > $$\\rho_{\\max} = \\frac{M \\cdot k \\cdot X_{\\text{frame}}}{M(k \\cdot X_{\\text{frame}} + X_{\\text{token}} + \\tau) + \\tau}$$\n"
        "  Because single-frame waits once ($\\tau'$) per token cycle.\n"
    )
    bq_screen = (
        "  - Official solution:\n"
        "  ▎ After $k$ frames each station waits one ring latency time.\n"
        "  ▎ $$\\rho_{\\max} = \\frac{M \\cdot k \\cdot X_{\\text{frame}}}{M(k \\cdot X_{\\text{frame}} + X_{\\text{token}} + \\tau) + \\tau}$$\n"
        "  ▎ Because single-frame waits once ($\\tau'$) per token cycle.\n"
        "\n"
        "  ---\n"
    )
    with edge_workspace() as ws:
        page = _open(ws)
        page.route("**/api/term/math", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"session": True, "sid": "bq", "stamp": "bq-1", "unchanged": False, "messages": [bq_source]}),
        ))
        fixture = ws.root / "bq-math.txt"
        fixture.write_text(bq_screen, encoding="utf-8")
        _shell_command(page, _MAIN, f"/bin/cat {shlex.quote(str(fixture))}")
        _screen_has(page, "per token cycle.")
        page.wait_for_function("() => document.querySelectorAll('.ws-math-layer .ws-math-block').length === 1"
                               " && document.querySelectorAll('.ws-math-layer .ws-math-mark').length === 0",
                               timeout=8000)
        info = page.evaluate("""() => {
            const b = document.querySelector('.ws-math-layer .ws-math-block');
            const inner = b.querySelector('.ws-math-flow-inner');
            const disp = b.querySelector('.ws-math-disp-body');
            const dr = disp.getBoundingClientRect();
            return {
                katexCount: b.querySelectorAll('.katex').length,
                errors: b.querySelectorAll('.katex-error').length,
                clipped: inner.getBoundingClientRect().height > b.getBoundingClientRect().height + 1,
                quoteBars: b.querySelectorAll('.ws-math-quote-bar').length,
                dispCenter: [dr.left + dr.width / 2, dr.top + dr.height / 2],
            };
        }""")
        assert info["katexCount"] == 3 and info["errors"] == 0 and info["clipped"] is False and info["quoteBars"] == 3, info
        # Hovering the reflowed display fraction opens the tooltip card with the full original LaTeX copy.
        page.mouse.move(*info["dispCenter"])
        card = page.locator(".ws-math-pop")
        expect(card).to_be_visible()
        card.get_by_role("button", name="复制 LaTeX").click()
        expect(card.get_by_role("button", name="已复制")).to_be_visible()
        assert "\\rho_{\\max}" in page.evaluate("window.__edgeClipboard.writes")[-1]


def test_edge_term_math_overscan_scroll_stability(edge_workspace):
    bq_source = (
        "- Official solution:\n"
        "  > *After $k$ frames each station waits one ring latency time.*\n"
        "  > $$\\rho_{\\max} = \\frac{M \\cdot k \\cdot X_{\\text{frame}}}{M(k \\cdot X_{\\text{frame}} + X_{\\text{token}} + \\tau) + \\tau}$$\n"
        "  Because single-frame waits once ($\\tau'$) per token cycle.\n"
    )
    doc_lines = [
        "  - Official solution:",
        "  ▎ After $k$ frames each station waits one ring latency time.",
        "  ▎ $$\\rho_{\\max} = \\frac{M \\cdot k \\cdot X_{\\text{frame}}}{M(k \\cdot X_{\\text{frame}} + X_{\\text{token}} + \\tau) + \\tau}$$",
        "  ▎ Because single-frame waits once ($\\tau'$) per token cycle.",
        "",
        *[f"  Scroll filler paragraph line {i:02d} with distinct text {i * 31}" for i in range(60)],
    ]
    with edge_workspace() as ws:
        page = _open(ws)
        page.route("**/api/term/math", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"session": True, "sid": "ov", "stamp": "ov-1", "unchanged": False, "messages": [bq_source]}),
        ))

        def draw_frame(offset):
            page.evaluate("""([allLines, off]) => {
                const t = window.__suiteTerms.main;
                const rows = t.rows;
                const contentRows = Math.max(8, rows - 3);
                const slice = allLines.slice(off, off + contentRows);
                while (slice.length < contentRows) slice.push('');
                const rule = '─'.repeat(t.cols);
                const frame = [...slice, rule, '❯ ', ''];
                const out = '\\x1b[?2026h\\x1b[?1049h\\x1b[H\\x1b[2J' + frame.join('\\r\\n') + '\\x1b[?2026l';
                t.write(out);
            }""", [doc_lines, offset])

        draw_frame(0)
        page.wait_for_function("() => document.querySelectorAll('.ws-math-layer .ws-math-block').length === 1", timeout=8000)
        # Wait for the one-time KaTeX webfont load + its 80 ms re-measure settle before capturing
        # the steady-state reflow block reference for scroll invariance checks.
        page.evaluate("() => document.fonts.ready")
        page.wait_for_timeout(150)
        initial = page.evaluate("""() => {
            const layer = document.querySelector('.ws-math-layer');
            const b = layer.querySelector('.ws-math-block');
            window.__savedBlock = b;
            return {
                height: b.getBoundingClientRect().height,
                layerBottom: layer.style.bottom,
                layerHeight: parseFloat(layer.style.height),
                screenHeight: document.querySelector('.xterm-screen').getBoundingClientRect().height,
            };
        }""")
        assert initial["layerBottom"] == "auto" and initial["layerHeight"] < initial["screenHeight"], initial

        # Scroll down 2 rows so the top of the reflow block clips past row 0: exact same DOM node kept,
        # never truncated or rebuilt, with negative translate3d Y.
        draw_frame(2)
        page.wait_for_timeout(250)
        partial = page.evaluate("""() => {
            const layer = document.querySelector('.ws-math-layer');
            const b = layer.querySelector('.ws-math-block');
            return {
                hasBlock: !!b,
                sameNode: b === window.__savedBlock,
                height: b?.getBoundingClientRect().height ?? null,
                transform: b?.style.transform ?? null,
                visibility: b?.style.visibility ?? null,
                childClasses: Array.from(layer.children).map((c) => c.className),
            };
        }""")
        assert partial["hasBlock"] and partial["sameNode"] is True, json.dumps({"initial": initial, "partial": partial}, ensure_ascii=False)
        assert abs(partial["height"] - initial["height"]) < 0.5, (partial, initial)
        assert partial["visibility"] == "" and ",-" in partial["transform"].replace(" ", ""), partial

        # Scroll down 12 rows so the entire blockquote leaves the viewport -> parked in overscan.
        draw_frame(12)
        page.wait_for_function("() => document.querySelectorAll('.ws-math-layer .ws-math-block').length === 0", timeout=4000)

        # Scroll back up to offset 0 -> exact same DOM node restored cleanly with full height and 0 marks!
        draw_frame(6)
        page.wait_for_timeout(60)
        draw_frame(0)
        page.wait_for_function("() => document.querySelectorAll('.ws-math-layer .ws-math-block').length === 1", timeout=4000)
        restored = page.evaluate("""() => {
            const b = document.querySelector('.ws-math-layer .ws-math-block');
            return {
                sameNode: b === window.__savedBlock,
                height: b.getBoundingClientRect().height,
                marks: document.querySelectorAll('.ws-math-layer .ws-math-mark').length,
                visibility: b.style.visibility,
            };
        }""")
        assert restored["sameNode"] is True and restored["marks"] == 0 and restored["visibility"] == "", restored
        assert abs(restored["height"] - initial["height"]) < 0.5, (restored, initial)


def test_edge_term_math_void_compression_and_mixed_exact_loose_emphasis(edge_workspace):
    md_source = (
        "把“去噪 $\\mathcal{O}$”反过来，变成“在干净 $\\mathcal{O}$ 下隔离去噪 $\\mathcal{U}$ 的局部片段”：\n\n"
        "- 前提区 $\\mathcal{O}_{\\text{prem}}$ 保持 $\\sigma=0$，规划区 $\\mathcal{U}_{\\text{plan}}$ 加噪，"
        "只保留每个位置看 $\\mathcal{O}_{\\text{prem}}$ + 自身周围半径 $w$。\n"
        "- 检测期测 $\\mathcal{U}_{\\text{plan}}$ 的方差。\n"
    )
    screen_text = (
        "  把“去噪 $\\mathcal{O}$”反过来，变成“在干净 $\\mathcal{O}$ 下隔离去噪 $\\mathcal{U}$ 的局部片段”：\n"
        "\n"
        "  - 前提区 $\\mathcal{O}_{\\text{prem}}$ 保持 $\\sigma=0$，规划区 $\\mathcal{U}{\\text{plan}}$ 加噪，\n"
        "    只保留每个位置看 $\\mathcal{O}{\\text{prem}}$ + 自身周围半径 $w$。\n"
        "  - 检测期测 $\\mathcal{U}_{\\text{plan}}$ 的方差。\n"
        "\n"
    )
    with edge_workspace() as ws:
        page = _open(ws)
        page.route("**/api/term/math", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"session": True, "sid": "mix", "stamp": "mix-1", "unchanged": False, "messages": [md_source]}),
        ))
        fixture = ws.root / "mixed-void.txt"
        fixture.write_text(screen_text, encoding="utf-8")
        _shell_command(page, _MAIN, f"clear; /bin/cat {shlex.quote(str(fixture))}")
        _screen_has(page, "的方差。")
        page.wait_for_function("() => document.querySelectorAll('.ws-math-layer .ws-math-block').length === 3"
                               " && document.querySelectorAll('.ws-math-layer .ws-math-mark').length === 0",
                               timeout=8000)
        info = page.evaluate("""() => {
            const blocks = [...document.querySelectorAll('.ws-math-layer .ws-math-block')];
            return blocks.map((b) => ({
                katex: b.querySelectorAll('.katex').length,
                errors: b.querySelectorAll('.katex-error').length,
                hasRawDollar: b.textContent.includes('$'),
                hasRawMathcal: b.textContent.includes('mathcal'),
                nobrQuotes: [...b.querySelectorAll('.ws-math-nobr')].filter((n) => n.textContent.includes('”')).length,
            }));
        }""")
        assert len(info) == 3, info
        assert all(b["errors"] == 0 and not b["hasRawDollar"] and not b["hasRawMathcal"] for b in info), info
        # Line 1: 3 calligraphic symbols compressed with zero raw TeX and closing quote glued;
        # Line 2: all 5 formulas (including both emphasis-eaten U_plan and O_prem) rendered;
        # Line 3: exact U_plan rendered.
        assert [b["katex"] for b in info] == [3, 5, 1], info
        assert info[0]["nobrQuotes"] == 1, info


def test_edge_term_math_preloads_open_windows_for_instant_switch(edge_workspace):
    win1_md = "第一窗把“去噪 $\\mathcal{O}$”反过来，变成“在干净 $\\mathcal{O}$ 下隔离去噪 $\\mathcal{U}$”。\n"
    win2_md = "第二窗把“切断 $\\mathcal{U}$”内部串供，直接去干净 $\\mathcal{O}_{\\text{prem}}$ 里寻址。\n"
    win1_screen = "  第一窗把“去噪 $\\mathcal{O}$”反过来，变成“在干净 $\\mathcal{O}$ 下隔离去噪 $\\mathcal{U}$”。\n\n"
    win2_screen = "  第二窗把“切断 $\\mathcal{U}$”内部串供，直接去干净 $\\mathcal{O}_{\\text{prem}}$ 里寻址。\n\n"
    with edge_workspace(use_tmux=True) as ws:
        state = {"active": 1, "preloads": 0, "block_single_after_preload": False, "blocked_singles": 0, "seq": 0}

        def strip_payload():
            return {
                "ok": True,
                "ws": [
                    {"i": 1, "active": state["active"] == 1, "bell": False, "name": "win1", "title": "win1"},
                    {"i": 2, "active": state["active"] == 2, "bell": False, "name": "win2", "title": "win2"},
                ],
            }

        def handle_windows(route):
            route.fulfill(status=200, content_type="application/json", body=json.dumps(strip_payload()))

        def handle_watch(route):
            # The strip prefers the SSE watch: serve the current two-window snapshot as one event; the short
            # retry makes EventSource reconnect at once, so later active-window changes arrive the same way.
            state["seq"] += 1
            route.fulfill(
                status=200, content_type="text/event-stream", headers={"Cache-Control": "no-cache"},
                body=f"retry: 100\nid: {state['seq']}\ndata: {json.dumps(strip_payload())}\n\n",
            )

        def handle_math(route):
            body = route.request.post_data_json or {}
            if body.get("all") is True:
                state["preloads"] += 1
                known = body.get("known") or {}
                route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({
                        "ok": True,
                        "windows": [
                            {"i": 1, "active": state["active"] == 1, "sid": "s1", "stamp": "st1",
                             "unchanged": known.get("s1") == "st1", "partial": False,
                             "messages": [] if known.get("s1") == "st1" else [win1_md]},
                            {"i": 2, "active": state["active"] == 2, "sid": "s2", "stamp": "st2",
                             "unchanged": known.get("s2") == "st2", "partial": True,
                             "messages": [] if known.get("s2") == "st2" else [win2_md]},
                        ],
                    }),
                )
                return
            if state["block_single_after_preload"]:
                state["blocked_singles"] += 1
                route.abort()
                return
            if state["active"] == 1:
                route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"session": True, "sid": "s1", "stamp": "st1", "unchanged": False, "messages": [win1_md]}),
                )
            else:
                route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"session": True, "sid": "s2", "stamp": "st2", "unchanged": False, "messages": [win2_md]}),
                )

        # Route the strip sources before the page loads: the watch stream opens during startup.
        page = ws.open_page(path=None)
        page.add_init_script(_TERMINAL_PROBE)
        page.route("**/api/tmux/watch*", handle_watch)
        page.route("**/api/tmux/windows", handle_windows)
        page.route("**/api/term/math", handle_math)
        page.goto(ws.url + "/", wait_until="domcontentloaded")
        _connected(page)
        # Wait for the routed 2-window strip to arrive (which triggers background {all: true} preload)
        # and for tmux's initial resize paint to settle before writing our synthetic alternate-screen frames.
        deadline = time.monotonic() + 6.0
        while state["preloads"] < 1:
            assert time.monotonic() < deadline, "expected background {all: true} preload"
            page.wait_for_timeout(50)
        page.wait_for_timeout(300)

        def draw_screen(text):
            page.evaluate("""(txt) => {
                const t = window.__suiteTerms.main;
                const lines = txt.split('\\n');
                const rule = '─'.repeat(t.cols);
                const pad = Math.max(0, t.rows - lines.length - 3);
                const frame = [...lines, ...Array(pad).fill(''), rule, '❯ ', ''];
                t.write('\\x1b[?2026h\\x1b[?1049h\\x1b[H\\x1b[2J' + frame.join('\\r\\n') + '\\x1b[?2026l');
            }""", text)

        draw_screen(win1_screen)
        page.wait_for_function("() => document.querySelectorAll('.ws-math-layer .ws-math-block').length === 1", timeout=8000)
        page.evaluate("() => document.fonts.ready")
        page.wait_for_timeout(200)
        page.evaluate("() => { window.__win1Block = document.querySelector('.ws-math-layer .ws-math-block'); }")

        # Abort all single-window /api/term/math fetches while switching to window 2: proves window 2
        # renders purely from preloaded transcript + pre-warmed KaTeX templates & measured sizes!
        state["active"] = 2
        state["block_single_after_preload"] = True
        draw_screen(win2_screen)
        page.wait_for_function(
            "() => { const b = document.querySelector('.ws-math-layer .ws-math-block'); "
            "return b && b !== window.__win1Block && b.querySelectorAll('.katex').length === 2 && !b.textContent.includes('$'); }",
            timeout=4000,
        )

        # Switch back to window 1 (still zero network!) -> exact same window 1 DOM block restored!
        state["active"] = 1
        draw_screen(win1_screen)
        page.wait_for_function(
            "() => document.querySelector('.ws-math-layer .ws-math-block') === window.__win1Block",
            timeout=4000,
        )


def test_edge_term_math_reflows_osc8_link_rows_and_preserves_clicking(edge_workspace):
    from playwright.sync_api import expect

    md_source = (
        "我核对了 prosqa01/models.py：只见过局部小窗加噪的 $\\sigma$ 场，"
        "以及 $\\sigma_{\\mathcal{U}}=1$ 在 $\\mathcal{O}$ 上撒随机小窗（见结尾 link.txt）。\n"
    )
    with edge_workspace() as ws:
        target = ws.docs / "prosqa01" / "models.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# line 1\n# line 2\nx = 42\n", encoding="utf-8")
        end_file = ws.docs / "link.txt"
        end_file.write_text("trailing target\n", encoding="utf-8")

        page = _open(ws)
        page.route("**/api/term/math", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"session": True, "sid": "lnk", "stamp": "lnk-1", "unchanged": False, "messages": [md_source]}),
        ))
        osc_line = (
            f"  我核对了 \x1b[94m\x1b]8;;file://{target}#L3\x1b\\prosqa01/models.py\x1b[39m\x1b]8;;\x1b\\："
            "只见过局部小窗加噪的 $\\sigma$ 场，以及 $\\sigma_{\\mathcal{U}}=1$ 在 $\\mathcal{O}$ 上撒随机小窗"
            f"（见结尾 \x1b[94m\x1b]8;;file://{end_file}\x1b\\link.txt\x1b[39m\x1b]8;;\x1b\\）。\r\n"
        )
        page.evaluate("""(line) => {
            const t = window.__suiteTerms.main;
            t.write('\\x1b[?2026h\\x1b[?1049h\\x1b[H\\x1b[2J' + line + '\\r\\n\\x1b[?2026l');
        }""", osc_line)
        page.wait_for_function(
            "() => document.querySelectorAll('.ws-math-layer .ws-math-block').length === 1"
            " && document.querySelectorAll('.ws-math-layer .ws-math-block .ws-math-link').length === 2",
            timeout=8000,
        )
        info = page.evaluate("""() => {
            const b = document.querySelector('.ws-math-layer .ws-math-block');
            const links = [...b.querySelectorAll('.ws-math-link')].map((el) => {
                const r = el.getBoundingClientRect();
                return { text: el.textContent, href: el.getAttribute('data-link'), cx: r.left + r.width / 2, cy: r.top + r.height / 2 };
            });
            return { katex: b.querySelectorAll('.katex').length, hasRawDollar: b.textContent.includes('$'), links };
        }""")
        assert info["katex"] == 3 and not info["hasRawDollar"], info
        assert [l["text"] for l in info["links"]] == ["prosqa01/models.py", "link.txt"], info

        # Clicking the shifted trailing link (link.txt moved far left after reflowing 3 formulas!)
        # still opens link.txt in the preview pane cleanly via hitOverride.
        title = page.locator("[data-role='preview-title']")
        trail = info["links"][1]
        page.mouse.click(trail["cx"], trail["cy"])
        expect(title).to_have_text("link.txt", timeout=6000)
        expect(page.locator("#preview-pane")).to_contain_text("trailing target")

        # Clicking the leading OSC-8 link opens models.py too.
        lead = info["links"][0]
        page.mouse.click(lead["cx"], lead["cy"])
        expect(title).to_have_text("models.py", timeout=6000)
        expect(page.locator("#preview-pane")).to_contain_text("x = 42")


def test_edge_term_math_rescues_trapped_underbrace_display_in_dense_list(edge_workspace):
    md_source = "\n".join([
        "- **Slide 4**：删掉多频率求和 $\\sum_{i=1}^M \\alpha_i(\\cdots)$ 和积分 $\\left|\\int_0^{\\tau_f} a(\\tau)\\mathrm{d}\\tau\\right|^2$。",
        "- **Slide 8**：只留一行带大括号标注的二自由度控制律：",
        "  $$a_k = \\operatorname{clip}\\!\\bigl(\\underbrace{a_{\\mathrm{ff},k}}_{\\text{QP feedforward}} - \\underbrace{K_d^\\star(\\hat z_{k|k} - z_{\\mathrm{ref},k})}_{\\text{LQR + Kalman feedback}}\\bigr)$$",
        "  观众扫一眼就懂你们控制器长什么样。",
        "- **Slide 10**：删掉右上角的方差求和公式框，让曲线图直接占满中间区域。",
    ])
    screen_lines = [
        "  - Slide 4：删掉多频率求和 $\\sum_{i=1}^M \\alpha_i(\\cdots)$ 和积分 $\\left|\\int_0^{\\tau_f} a(\\tau)\\mathrm{d}\\tau\\right|^2$。",
        "  - Slide 8：只留一行带大括号标注的二自由度控制律：",
        "    $$a_k = \\operatorname{clip}\\!\\bigl(\\underbrace{a_{\\mathrm{ff},k}}{\\text{QP feedforward}} - \\underbrace{K_d^\\star(\\hat z{k|k} - z_{\\mathrm{ref},k})}_{\\text{LQR + Kalman feedback}}\\bigr)$$",
        "    观众扫一眼就懂你们控制器长什么样。",
        *[f"  - Slide {10 + i}：额外连续要点第 {i} 行，中间没有任何空行阻断。" for i in range(12)],
        "",
        "  更新后的文件列表",
        "",
    ]
    with edge_workspace() as ws:
        page = _open(ws)
        page.set_viewport_size({"width": 2000, "height": 900})
        page.wait_for_timeout(900)
        page.route("**/api/term/math", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"session": True, "sid": "ub", "stamp": "ub-1", "unchanged": False, "messages": [md_source]}),
        ))
        page.wait_for_timeout(900)
        page.evaluate("""(ls) => {
            const t = window.__suiteTerms.main;
            t.write('\\x1b[?2026h\\x1b[?1049h\\x1b[H\\x1b[2J' + ls.join('\\r\\n') + '\\r\\n\\x1b[?2026l');
        }""", screen_lines)
        page.wait_for_function(
            "() => document.querySelectorAll('.ws-math-layer .ws-math-block .ws-math-disp-body .katex').length === 1"
            " && document.querySelectorAll('.ws-math-layer .ws-math-mark').length === 0",
            timeout=8000,
        )
        info = page.evaluate("""() => {
            const blocks = [...document.querySelectorAll('.ws-math-layer .ws-math-block')];
            return blocks.map((b) => ({
                katex: b.querySelectorAll('.katex').length,
                errors: b.querySelectorAll('.katex-error').length,
                hasRawDollar: b.textContent.includes('$'),
                dispMode: !!b.querySelector('.ws-math-disp-body .katex-display'),
                clipped: b.querySelector('.ws-math-flow-inner').getBoundingClientRect().height > b.getBoundingClientRect().height + 1,
            }));
        }""")
        assert sum(b["katex"] for b in info) == 3, info
        assert any(b["dispMode"] for b in info), info
        assert all(b["errors"] == 0 and not b["hasRawDollar"] and not b["clipped"] for b in info), info


def test_edge_term_math_page_cosolve_breaks_through_cached_inline_reflow_to_borrow_blanks(edge_workspace):
    # Frame 1 mounts a cached 1-row inline reflow block ($\mathcal{O}$) at row 2.
    # Frame 2 reveals a tall trapped display fraction at row 5 with the page's only blank rows at
    # rows 0..1 (above the cached row-2 reflow block!). Page-region co-solving dissolves the stale
    # wall and unifies the region so the trapped display formula renders at full \displaystyle (0 marks).
    md_source = "\n".join([
        "前置说明段把“去噪 $\\mathcal{O}$”反过来，在干净 $\\mathcal{O}$ 下隔离去噪 $\\mathcal{U}$。",
        "紧密衔接正文第一行说明控制结构。",
        "紧密衔接正文第二行给出闭式表达：",
        "$$a_k = \\operatorname{clip}\\!\\bigl(\\underbrace{a_{\\mathrm{ff},k}}_{\\text{QP feedforward}} - \\underbrace{K_d^\\star(\\hat z_{k|k} - z_{\\mathrm{ref},k})}_{\\text{LQR + Kalman feedback}}\\bigr)$$",
        "紧密结尾说明行。",
    ])
    frame1 = [
        "",
        "",
        "  前置说明段把“去噪 $\\mathcal{O}$”反过来，在干净 $\\mathcal{O}$ 下隔离去噪 $\\mathcal{U}$。",
        "  紧密衔接正文第一行说明控制结构。",
        "  紧密衔接正文第二行给出闭式表达：",
        "  ❯ bottom prompt barrier",
    ]
    frame2 = [
        "",
        "",
        "  前置说明段把“去噪 $\\mathcal{O}$”反过来，在干净 $\\mathcal{O}$ 下隔离去噪 $\\mathcal{U}$。",
        "  紧密衔接正文第一行说明控制结构。",
        "  紧密衔接正文第二行给出闭式表达：",
        "  $$a_k = \\operatorname{clip}\\!\\bigl(\\underbrace{a_{\\mathrm{ff},k}}{\\text{QP feedforward}} - \\underbrace{K_d^\\star(\\hat z{k|k} - z_{\\mathrm{ref},k})}_{\\text{LQR + Kalman feedback}}\\bigr)$$",
        "  紧密结尾说明行。",
        "  ❯ bottom prompt barrier",
    ]
    with edge_workspace() as ws:
        page = _open(ws)
        page.set_viewport_size({"width": 2000, "height": 900})
        page.wait_for_timeout(900)
        page.route("**/api/term/math", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"session": True, "sid": "co", "stamp": "co-1", "unchanged": False, "messages": [md_source]}),
        ))
        page.wait_for_timeout(900)

        def write_lines(lines):
            page.evaluate("""(ls) => {
                const t = window.__suiteTerms.main;
                t.write('\\x1b[?2026h\\x1b[?1049h\\x1b[H\\x1b[2J' + ls.join('\\r\\n') + '\\r\\n\\x1b[?2026l');
            }""", lines)

        # Frame 1: mount the row-2 inline reflow block.
        write_lines(frame1)
        page.wait_for_function("() => document.querySelectorAll('.ws-math-layer .ws-math-block').length === 1", timeout=8000)

        # Frame 2: trapped tall display formula arrives below row 2; the only blanks are at rows 0..1 above row 2.
        write_lines(frame2)
        page.wait_for_function(
            "() => document.querySelectorAll('.ws-math-layer .ws-math-block .ws-math-disp-body .katex').length === 1"
            " && document.querySelectorAll('.ws-math-layer .ws-math-mark').length === 0",
            timeout=8000,
        )
        info = page.evaluate("""() => {
            const blocks = [...document.querySelectorAll('.ws-math-layer .ws-math-block')];
            return blocks.map((b) => ({
                katex: b.querySelectorAll('.katex').length,
                errors: b.querySelectorAll('.katex-error').length,
                hasRawDollar: b.textContent.includes('$'),
                dispMode: !!b.querySelector('.ws-math-disp-body .katex-display'),
                clipped: b.querySelector('.ws-math-flow-inner').getBoundingClientRect().height > b.getBoundingClientRect().height + 1,
            }));
        }""")
        assert sum(b["katex"] for b in info) == 4, info
        assert any(b["dispMode"] for b in info), info
        assert all(b["errors"] == 0 and not b["hasRawDollar"] and not b["clipped"] for b in info), info


def test_edge_term_math_systemic_hardening_real_layout_and_css(edge_workspace):
    # Real-browser proof of the systemic invariants that fake DOM cannot verify:
    # 1. Markdown `---` above Claude's `─── / ❯ ` input box does NOT clip formulas below it.
    # 2. Leading ANSI-highlighted inline code does not split its paragraph or tint the block bg;
    #    SGR 8 hidden text stays hidden; double closing punctuation `），` stays glued in .ws-math-nobr.
    # 3. Undefined KaTeX macro (`\unknowncmd`) throws ParseError and falls back to mark (no red #cc0000 text).
    # 4. xterm DOM-renderer `span:not(.xterm-bold)` injection cannot override `\mathbf{W}` weight 700.
    # 5. Display formula with `\tag{7}` survives tight fitting without horizontal clipping.
    md_source = "\n".join([
        "- 第一行说明带行内公式（参见 $\\mathbf{W}x_1$），然后折到下一行继续写出 `foo_bar` 与 $\\mathcal{E}(x, y) \\approx 1.0$），以及隐藏词。",
        "",
        "---",
        "",
        "分割线下方公式 $\\alpha_1 + \\beta_1 = 1$ 与未定义宏 $\\unknowncmd{z}$ 同时存在。",
        "",
        "$$a_k = \\frac{1}{1 + \\lambda} \\tag{7}$$",
    ])
    with edge_workspace() as ws:
        page = _open(ws)
        page.set_viewport_size({"width": 1400, "height": 900})
        page.wait_for_timeout(900)
        page.route("**/api/term/math", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"session": True, "sid": "hard", "stamp": "hard-1", "unchanged": False, "messages": [md_source]}),
        ))
        page.wait_for_timeout(900)

        page.evaluate("""() => {
            const t = window.__suiteTerms.main;
            const cols = t.cols;
            const hr = '  ' + '─'.repeat(Math.min(48, cols - 4));
            const boxRule = '─'.repeat(cols);
            const lines = [
                '  - 第一行说明带行内公式（参见 $\\\\mathbf{W}x_1$），然后折到下一行继续写出',
                '    \\x1b[48;2;43;45;48mfoo_bar\\x1b[0m 与 $\\\\mathcal{E}(x, y) \\\\approx 1.0$），以及\\x1b[8mSECRET\\x1b[28m隐藏词。',
                '',
                hr,
                '',
                '  分割线下方公式 $\\\\alpha_1 + \\\\beta_1 = 1$ 与未定义宏 $\\\\unknowncmd{z}$ 同时存在。',
                '',
                '  $$a_k = \\\\frac{1}{1 + \\\\lambda} \\\\tag{7}$$',
                '',
                boxRule,
                '❯ ',
                boxRule,
            ];
            t.write('\\x1b[?2026h\\x1b[?1049h\\x1b[H\\x1b[2J' + lines.join('\\r\\n') + '\\r\\n\\x1b[?2026l');
        }""")

        page.wait_for_function(
            "() => document.querySelectorAll('.ws-math-layer .katex').length >= 4"
            " && document.querySelectorAll('.ws-math-layer .ws-math-mark').length === 1",
            timeout=10000,
        )

        # Simulate xterm DOM renderer's injected `span:not(.xterm-bold)` rule on the `.xterm` ancestor
        # to prove `.ws-math-layer` CSS isolation keeps `\mathbf{W}` bold (font-weight: 700).
        result = page.evaluate("""() => {
            const layer = document.querySelector('.ws-math-layer');
            const xterm = layer.closest('.xterm');
            xterm.classList.add('xterm-dom-renderer-owner-99');
            const st = document.createElement('style');
            st.textContent = '.xterm-dom-renderer-owner-99 span:not(.xterm-bold) { font-weight: 400; }';
            document.head.appendChild(st);
            try {
                const blocks = [...layer.querySelectorAll('.ws-math-block')];
                const katexEls = [...layer.querySelectorAll('.katex')];
                const marks = [...layer.querySelectorAll('.ws-math-mark')];
                const redErrors = [...layer.querySelectorAll('[style*="#cc0000"], [style*="rgb(204, 0, 0)"], .katex-error')];
                const mathbf = layer.querySelector('.katex .mathbf');
                const nobrs = [...layer.querySelectorAll('.ws-math-nobr')].map((n) => n.textContent);
                const layerText = layer.textContent || '';
                const clippedX = blocks.some((b) => {
                    const inner = b.querySelector('.ws-math-flow-inner');
                    return inner && inner.scrollWidth > b.getBoundingClientRect().width + 1;
                });
                const clippedY = blocks.some((b) => {
                    const inner = b.querySelector('.ws-math-flow-inner');
                    return inner && inner.getBoundingClientRect().height > b.getBoundingClientRect().height + 1;
                });
                const taintedBg = blocks.some((b) => getComputedStyle(b).backgroundColor === 'rgb(43, 45, 48)');
                return {
                    katexCount: katexEls.length,
                    markCount: marks.length,
                    redErrorCount: redErrors.length,
                    mathbfWeight: mathbf ? getComputedStyle(mathbf).fontWeight : null,
                    hasSecret: layerText.includes('SECRET'),
                    hasTag7: layerText.includes('(7)'),
                    nobrs,
                    clippedX,
                    clippedY,
                    taintedBg,
                };
            } finally {
                st.remove();
                xterm.classList.remove('xterm-dom-renderer-owner-99');
            }
        }""")
        assert result["katexCount"] >= 4, result
        assert result["markCount"] == 1, result
        assert result["redErrorCount"] == 0, result
        assert result["mathbfWeight"] in ("700", "bold"), result
        assert result["hasSecret"] is False, result
        assert result["hasTag7"] is True, result
        assert any("），" in s for s in result["nobrs"]), result
        assert result["clippedX"] is False and result["clippedY"] is False, result
        assert result["taintedBg"] is False, result


def test_edge_term_math_osc8_uri_change_invalidates_same_text_reflow_block(edge_workspace):
    # Same visible text on screen, but OSC-8 hyperlink URI changes from target-a.py to target-b.py:
    # reflowIntact must detect the URI change via rowLinkSigs and rebuild data-link immediately.
    md_source = "打开源码详情（参见 $\\mathcal{O}_{\\text{prem}}$ 与 $\\mathcal{U}_{\\text{plan}}$）并查看说明。"
    with edge_workspace() as ws:
        page = _open(ws)
        page.set_viewport_size({"width": 1400, "height": 900})
        page.wait_for_timeout(900)
        page.route("**/api/term/math", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"session": True, "sid": "osc", "stamp": "osc-1", "unchanged": False, "messages": [md_source]}),
        ))
        page.wait_for_timeout(900)

        def write_osc(uri: str):
            page.evaluate("""(u) => {
                const t = window.__suiteTerms.main;
                const link = `\\x1b]8;;${u}\\x07打开源码详情\\x1b]8;;\\x07`;
                const line = `  ${link}（参见 $\\\\mathcal{O}_{\\\\text{prem}}$ 与 $\\\\mathcal{U}_{\\\\text{plan}}$）并查看说明。`;
                t.write('\\x1b[?2026h\\x1b[?1049h\\x1b[H\\x1b[2J' + line + '\\r\\n\\x1b[?2026l');
            }""", uri)

        write_osc("file:///tmp/target-a.py")
        page.wait_for_function(
            "() => document.querySelector('.ws-math-layer .ws-math-block .ws-math-link')?.getAttribute('data-link') === 'file:///tmp/target-a.py'",
            timeout=8000,
        )
        write_osc("file:///tmp/target-b.py")
        page.wait_for_function(
            "() => document.querySelector('.ws-math-layer .ws-math-block .ws-math-link')?.getAttribute('data-link') === 'file:///tmp/target-b.py'",
            timeout=8000,
        )
