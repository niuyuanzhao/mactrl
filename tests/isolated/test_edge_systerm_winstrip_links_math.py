"""Independent shell, tmux strip, terminal links and math in real Microsoft Edge."""

import hashlib
import hmac
import json
import re
import shlex
import stat
import time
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
    const keys = window.__suiteCaptureKeys = new Set();
    for (const [method, op] of [['addEventListener', 'add'], ['removeEventListener', 'delete']]) {
        const original = document[method];
        document[method] = function (type, listener, options) {
            if (type === 'keydown' && (options === true || options?.capture)) keys[op](listener);
            return Reflect.apply(original, this, arguments);
        };
    }
})();"""


def _open(ws):
    from playwright.sync_api import expect

    page = ws.open_page(path=None)
    page.add_init_script(_TERMINAL_PROBE)
    page.goto(ws.url + "/", wait_until="domcontentloaded")
    expect(page.locator("#ws-status")).to_have_text("Connected")
    return page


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
        expect(page.locator("#ws-status")).to_have_text("Connected")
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
        expect(page.locator("#ws-status")).to_have_text("Connected")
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


def test_edge_term_math_renders_screen_and_selection_copies_and_unbinds_escape(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        page = _open(ws)
        inline, display = "$x_i^2$", r"\[\sum_{k=1}^n k\]"
        fixture = ws.root / "terminal-math.txt"
        fixture.write_text(f"Inline: {inline}\n{display}\nPlain percent: 50%\n", encoding="utf-8")
        _shell_command(page, _MAIN, f"/bin/cat {shlex.quote(str(fixture))}")
        _screen_has(page, "Plain percent: 50%")
        toggle = page.locator("#term-math")
        modal = page.get_by_role("dialog", name="公式预览")
        baseline = page.evaluate("window.__suiteCaptureKeys.size")
        toggle.click()
        expect(modal).to_be_focused()
        expect(modal.locator(".ws-math-title")).to_have_text("当前屏幕 · 1 行间 / 1 行内")
        expect(modal.locator(".katex")).to_have_count(2)
        expect(modal.locator(".ws-math-error")).to_have_count(0)
        assert modal.locator(".ws-math-source pre").all_text_contents() == [display, inline]
        modal.get_by_role("button", name="复制 LaTeX 源码").first.click()
        expect(modal.get_by_text("已复制", exact=True)).to_be_visible()
        assert page.evaluate("window.__edgeClipboard.writes") == [display]
        assert page.evaluate("window.__suiteCaptureKeys.size") == baseline + 1
        page.keyboard.press("Escape")
        expect(modal).to_have_count(0)
        assert page.evaluate("window.__suiteCaptureKeys.size") == baseline

        # Select only the inline expression using the actual xterm mouse surface.
        start, end = _cell(page, inline), _cell(page, inline, end=True)
        page.mouse.move(*start)
        page.mouse.down()
        page.mouse.move(*end, steps=8)
        page.mouse.up()
        page.wait_for_function("text => window.__suiteTerms.main.getSelection() === text", arg=inline)
        toggle.click()
        expect(modal.locator(".ws-math-title")).to_have_text("选区 · 0 行间 / 1 行内")
        expect(modal.locator(".katex")).to_have_count(1)
        assert modal.locator(".ws-math-source pre").all_text_contents() == [inline]
        page.keyboard.press("Escape")
        expect(modal).to_have_count(0)
        assert page.evaluate("window.__suiteCaptureKeys.size") == baseline
