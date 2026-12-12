"""Wave 6a isolated real-browser E2E test against live `python -m mpworkspace` + Microsoft Edge.

Runs strictly against an ephemeral loopback `--port 0` workspace server and an isolated
temporary Edge profile (`--mute-audio`, cleaned up in `finally`), never touching `:8850`.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import re
import subprocess
import sys

import pytest

from _edge_harness import SOCKET_PROBE, expect_terminal_connected

_PLATFORM_ROOT = Path(__file__).resolve().parents[2]
_WEB_DIR = _PLATFORM_ROOT / "packages" / "web"
_VENDOR_DIST = _WEB_DIR / "vendor" / "dist"
_EDGE_BIN = Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")


def _playwright_edge_available() -> bool:
    if not _EDGE_BIN.is_file():
        return False
    if not (_VENDOR_DIST / "xterm.js").is_file() or not (_VENDOR_DIST / "katex.min.js").is_file():
        return False
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        return False
    return True


def _build_pythonpath() -> str:
    paths = [
        str(p)
        for p in sorted(
            list(_PLATFORM_ROOT.glob("packages/*/src"))
            + list(_PLATFORM_ROOT.glob("packages/integrations/*/src"))
        )
    ]
    return os.pathsep.join(paths)


def _start_workspace(work_dir: Path, *, enable_bundles: tuple[str, ...] = ()) -> tuple[subprocess.Popen, str]:
    docs = work_dir / "docs"
    state = work_dir / "state"
    cache = work_dir / "cache"
    docs.mkdir(exist_ok=True)
    state.mkdir(exist_ok=True)
    cache.mkdir(exist_ok=True)

    cmd = [
        sys.executable,
        "-m",
        "mpworkspace",
        "--docs-root",
        str(docs),
        "--state-dir",
        str(state),
        "--cache-dir",
        str(cache),
        "--static-dir",
        str(_WEB_DIR),
        "--host",
        "127.0.0.1",
        "--port",
        "0",
    ]
    for bundle in enable_bundles:
        cmd.extend(["--enable", bundle])

    env = os.environ.copy()
    env["PYTHONPATH"] = _build_pythonpath()
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    line = proc.stdout.readline().strip() if proc.stdout else ""
    if not line.startswith("listening "):
        stderr = proc.stderr.read() if proc.stderr else ""
        proc.kill()
        proc.wait()
        raise AssertionError(f"mpworkspace failed to start: stdout={line!r} stderr={stderr}")
    return proc, line.split(" ", 1)[1]


def _stop_workspace(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()


@pytest.mark.skipif(not _playwright_edge_available(), reason="Microsoft Edge, Playwright, or synced vendor/dist unavailable")
def test_workspace_edge_disabled_means_zero_and_real_xterm_markdown_katex_xss(tmp_path: Path) -> None:
    from playwright.sync_api import sync_playwright

    # 1. Disabled-means-zero check (no optional bundles enabled)
    disabled_dir = tmp_path / "disabled"
    disabled_dir.mkdir()
    proc_disabled, base_disabled = _start_workspace(disabled_dir, enable_bundles=())
    edge_profile_disabled = tmp_path / "edge-disabled"
    edge_profile_disabled.mkdir()
    try:
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                str(edge_profile_disabled),
                executable_path=str(_EDGE_BIN),
                headless=True,
                args=["--mute-audio", "--no-first-run", "--disable-default-apps"],
            )
            try:
                page = ctx.new_page()
                requested_urls: list[str] = []
                console_errors: list[str] = []
                page_errors: list[str] = []
                page.on("request", lambda r: requested_urls.append(r.url))
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))

                page.goto(base_disabled + "/", wait_until="networkidle", timeout=20000)
                page.wait_for_selector("#terminal-main-viewport .xterm", timeout=10000)

                diag = page.evaluate("""() => ({
                    visibleOptionalButtons: Array.from(document.querySelectorAll('[data-optional-feature]')).filter(b => !b.hidden).length,
                    iframeCount: document.querySelectorAll('iframe').length,
                    iframeSandbox: document.querySelector('#preview-frame')?.getAttribute('sandbox'),
                })""")
                assert diag["visibleOptionalButtons"] == 0
                assert diag["iframeCount"] == 1
                assert diag["iframeSandbox"] == "allow-scripts"
                for forbidden in ("explainer", "translate", "control-panel", "voice"):
                    assert not any(f"/{forbidden}" in u for u in requested_urls), requested_urls
                assert console_errors == [], console_errors
                assert page_errors == [], page_errors
            finally:
                ctx.close()
    finally:
        _stop_workspace(proc_disabled)
        shutil.rmtree(edge_profile_disabled, ignore_errors=True)

    # 2. Full enabled-bundles E2E: real xterm.js, Markdown + KaTeX + prose safety + open-files strip + green status CSS
    enabled_dir = tmp_path / "enabled"
    docs = enabled_dir / "docs"
    docs.mkdir(parents=True)
    (docs / "notes.md").write_text(
        "# Workspace Math\n\n"
        "Inline formula: $E = mc^2$.\n\n"
        "Benign config prose: only=true and javascript: The Good Parts.\n\n"
        "```sh\nif [ \"$a\" = \"$b\" ]; then echo $HOME; fi\n```\n\n"
        "<iframe srcdoc=\"<script>window.__xss_iframe=1</script>\"></iframe>\n",
        encoding="utf-8",
    )
    (docs / "xss_<img src=x onerror=window.__xss_file=1>.txt").write_text("safe text\n", encoding="utf-8")

    proc_enabled, base_enabled = _start_workspace(
        enabled_dir,
        enable_bundles=("transcripts", "knowledge", "explainer", "documents", "voice", "notifications"),
    )
    edge_profile_enabled = tmp_path / "edge-enabled"
    edge_profile_enabled.mkdir()
    try:
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                str(edge_profile_enabled),
                executable_path=str(_EDGE_BIN),
                headless=True,
                args=["--mute-audio", "--no-first-run", "--disable-default-apps"],
            )
            try:
                page = ctx.new_page()
                page.add_init_script(SOCKET_PROBE)
                console_errors: list[str] = []
                page_errors: list[str] = []
                http_errors: list[tuple[int, str]] = []
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.on("response", lambda r: http_errors.append((r.status, r.url)) if r.status >= 400 else None)

                page.goto(base_enabled + "/", wait_until="networkidle", timeout=20000)
                page.wait_for_selector("#terminal-main-viewport .xterm", timeout=10000)
                page.wait_for_selector('#files-pane [data-rel="notes.md"]', timeout=10000)

                # Click notes.md -> verify open-files strip, rendered Markdown + KaTeX, code fence intact, no XSS
                page.click('#files-pane [data-rel="notes.md"]')
                page.wait_for_selector('#pvstrip [data-file-id]', timeout=10000)
                page.wait_for_selector('#preview-pane .katex', timeout=10000)

                # The 1:1 UI restore removed the #ws-status badge; read "Connected" from the terminal socket.
                expect_terminal_connected(page)
                page.keyboard.press("Tab")
                result = page.evaluate("""() => {
                    const root = getComputedStyle(document.documentElement);
                    const sheet = [...document.styleSheets].find(s => s.href?.includes('/shared/tokens.css'));
                    const banned = [...sheet.cssRules].some(rule => /amber|yellow|neon|badge-dot|status-dot/i.test(rule.cssText));
                    // With no status badge left to sample, probe the shared status classes directly.
                    const active = document.createElement('button');
                    active.className = 'ctl-xs is-active';
                    document.body.append(active);
                    const activeStyle = getComputedStyle(active);
                    const [activeBg, activeFg] = [activeStyle.backgroundColor, activeStyle.color];
                    active.remove();
                    const probe = document.createElement('button');
                    probe.className = 'ctl-xs is-active is-alert';
                    document.body.append(probe);
                    const alertStyle = getComputedStyle(probe);
                    const [alertBg, alertFg, activeOutline, outlineOffset] = [alertStyle.backgroundColor,
                        alertStyle.color, alertStyle.outlineColor, alertStyle.outlineOffset];
                    probe.focus();
                    const focus = getComputedStyle(probe).boxShadow;
                    probe.remove();
                    const rendered = document.querySelector('#preview-pane [data-role="preview-rendered"]');
                    const codeBlock = rendered?.querySelector('pre code');
                    return {
                        hasXterm: Boolean(document.querySelector('#terminal-main-viewport .xterm')),
                        hasTerminalGlobal: typeof window.Terminal === 'function',
                        hasMarkdownItGlobal: typeof window.markdownit === 'function',
                        hasKatexGlobal: typeof window.katex === 'object',
                        iframeCount: document.querySelectorAll('iframe').length,
                        iframeSandbox: document.querySelector('#preview-frame')?.getAttribute('sandbox'),
                        openStripCount: document.querySelectorAll('#pvstrip [data-file-id]').length,
                        hasKatexDom: Boolean(rendered?.querySelector('.katex')),
                        renderedText: rendered?.textContent ?? '',
                        codeBlockText: codeBlock?.textContent ?? '',
                        renderedHasIframe: Boolean(rendered?.querySelector('iframe')),
                        xssFile: window.__xss_file ?? null,
                        xssIframe: window.__xss_iframe ?? null,
                        dark: root.colorScheme, banned,
                        tiers: ['xs', 'sm', 'md', 'lg'].map(tier => ['h', 'r'].map(kind => root.getPropertyValue(`--ctl-${tier}-${kind}`).trim())),
                        activeBg, activeFg, alertBg, alertFg, activeOutline, outlineOffset, focus,
                        progressText: document.querySelector('#preview-pane [data-role="reading-progress"]')?.textContent ?? '',
                    };
                }""")

                assert result["hasXterm"] is True
                assert result["hasTerminalGlobal"] is True
                assert result["hasMarkdownItGlobal"] is True
                assert result["hasKatexGlobal"] is True
                assert result["iframeCount"] == 1
                assert result["iframeSandbox"] == "allow-scripts"
                assert result["openStripCount"] >= 1
                assert result["hasKatexDom"] is True
                assert "only=true" in result["renderedText"]
                assert "javascript: The Good Parts" in result["renderedText"]
                assert '"$a" = "$b"' in result["codeBlockText"]
                assert result["renderedHasIframe"] is False
                assert result["xssFile"] is None
                assert result["xssIframe"] is None
                assert result["dark"] == "dark" and not result["banned"]
                assert result["tiers"] == [["20px", "5px"], ["26px", "6px"], ["32px", "7px"], ["44px", "10px"]]
                # Status tokens of the 1:1 UI restore (cc08dbf, shared/tokens.css).
                assert result["activeBg"] == "rgb(46, 59, 50)", result
                assert result["activeFg"] == "rgb(34, 221, 102)", result
                assert result["alertBg"] == "rgb(204, 0, 0)", result
                assert result["alertFg"] == "rgb(255, 245, 245)", result
                assert result["activeOutline"] == "rgb(34, 221, 102)" and result["outlineOffset"] == "-2px"
                assert "rgb(90, 156, 248)" in result["focus"], result

                def luminance(css_rgb):
                    channels = [int(c) / 255 for c in css_rgb.removeprefix("rgb(").removesuffix(")").split(",")]
                    return sum(weight * (c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4)
                               for weight, c in zip((.2126, .7152, .0722), channels))

                for key in ("active", "alert"):
                    assert (luminance(result[key + "Fg"]) + .05) / (luminance(result[key + "Bg"]) + .05) >= 4.5
                assert result["progressText"] != "Syncing…", result

                # Open Explainer panel -> verify panel opens and triggers live job submission without console/page errors
                page.click("#toggle-explainer")
                page.wait_for_selector("#explainer-panel:not([hidden])", timeout=5000)
                page.fill('#explainer-panel [data-role="explainer-draft"]', "What is spectral radius?")
                page.click('#explainer-panel [data-action="explainer-start"]')
                page.wait_for_selector('#explainer-panel [data-turn-id]', timeout=10000)

                assert console_errors == [], console_errors
                assert page_errors == [], page_errors
                assert http_errors == [], http_errors
            finally:
                ctx.close()
    finally:
        _stop_workspace(proc_enabled)
        shutil.rmtree(edge_profile_enabled, ignore_errors=True)


def test_shell_layout_resizes_at_the_bottom_and_switches_one_mobile_pane(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        page = ws.open_page()
        expect_terminal_connected(page)
        heading = page.locator("#ws-main")
        files = page.locator("#files-pane")
        terminal = page.locator("#terminal-pane")
        handle = page.locator("#gutter-files")
        width = files.bounding_box()["width"]
        box = handle.bounding_box()
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] - 2
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x + 45, y, steps=3)
        page.mouse.up()
        resized = files.bounding_box()["width"]
        assert abs(resized - width - 45) <= 1
        assert page.evaluate("localStorage.getItem('ws:width:files')") == str(round(resized))
        page.reload()
        expect_terminal_connected(page)
        assert abs(files.bounding_box()["width"] - resized) <= 1
        page.set_viewport_size({"width": 393, "height": 800})
        expect(page.locator("#tabs")).to_be_visible()
        expect(handle).to_be_hidden()
        expect(terminal).to_be_visible()
        expect(files).to_be_hidden()
        assert terminal.bounding_box()["width"] == heading.bounding_box()["width"]
        page.locator('#tabs [data-pane="files"]').click()
        expect(heading).to_have_attribute("data-pane", "files")
        expect(files).to_be_visible()
        expect(terminal).to_be_hidden()
        expect(page.locator("#preview-pane")).to_be_hidden()
        assert files.bounding_box()["width"] == heading.bounding_box()["width"]
        page.set_viewport_size({"width": 1440, "height": 900})
        expect(handle).to_be_visible()
        assert abs(files.bounding_box()["width"] - resized) <= 1


def test_preview_popout_never_mounts_terminal_and_pull_preserves_prefs(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        ws.write_document("detached.md", "Preview window handoff")
        page = ws.open_page()
        expect_terminal_connected(page)
        page.locator('button[data-rel="detached.md"]').click()
        expect(page.locator('[data-role="preview-title"]')).to_have_text("detached.md")
        before = page.evaluate("[localStorage.filesoff, localStorage.pvoff]")
        with page.expect_popup() as popup:
            page.locator("#pvpop").click()
        child = popup.value
        expect(child.locator("body")).to_have_class(re.compile(r"\bpop\b"))
        expect(child.locator('[data-role="preview-title"]')).to_have_text("detached.md")
        expect(child.locator("#files-pane")).to_be_visible()
        expect(child.locator(".ws-terminal-viewport .xterm")).to_have_count(0)
        expect(page.locator("#files-pane")).to_be_hidden()
        expect(page.locator("#preview-pane")).to_be_hidden()
        expect(page.locator("#popout-stub")).to_be_visible()
        expect_terminal_connected(page)
        page.locator("#pvback").click()
        expect(page.locator('[data-role="preview-title"]')).to_have_text("detached.md")
        expect(page.locator("#files-pane")).to_be_visible()
        assert page.evaluate("[localStorage.filesoff, localStorage.pvoff]") == before


def test_detached_explainer_claim_survives_reload_and_retires_in_webview(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(enable=("explainer",)) as ws:
        page = ws.open_page()
        expect_terminal_connected(page)
        page.locator("#toggle-explainer").click()
        expect(page.locator("#explainer-panel")).to_be_visible()
        with page.expect_popup() as popup:
            page.locator("#expop").click()
        child = popup.value
        expect(child.locator("body")).to_have_class(re.compile(r"\bwin-explain\b"))
        expect(child.locator("#explainer-panel")).to_be_visible()
        expect(child.locator(".ws-terminal-viewport .xterm")).to_have_count(0)
        expect(page.locator("#exback")).to_be_visible()
        page.reload()
        expect(page.locator("#exback")).to_be_visible()
        expect(page.locator("#explainer-panel")).to_be_hidden()
        assert page.evaluate("localStorage.exoff") == "0"
        child.evaluate("window.close = () => {}")
        page.locator("#exback").click()
        expect(child.locator("#window-retired")).to_be_visible()
        expect(child.locator("#explainer-panel")).to_be_hidden()
        expect(page.locator("#explainer-panel")).to_be_visible()
        expect_terminal_connected(page)
        child.locator("#window-continue").click()
        expect(child.locator("#explainer-panel")).to_be_visible()
        expect(page.locator("#exback")).to_be_visible()
        assert page.evaluate("localStorage.exoff") == "0"


@pytest.mark.parametrize("suffix", ["md", "html"], ids=["parent", "sandboxed-frame"])
def test_alt_drag_preserves_preview_provenance_only_for_pure_preview(edge_workspace, suffix):
    from playwright.sync_api import expect

    with edge_workspace(enable=("explainer", "documents")) as ws:
        name = f"selection.{suffix}"
        ws.write_document(name, "Preview words for selection")
        page = ws.open_page()
        page.locator(f'button[data-rel="{name}"]').click()
        paragraph = (page.frame_locator("#preview-frame").locator("p") if suffix == "html"
                     else page.locator('#preview-pane [data-role="preview-rendered"] h1').first)
        expect(paragraph).to_be_visible()
        pv = paragraph.bounding_box()
        px, py = pv["x"] + 2, pv["y"] + 2
        rx = pv["x"] + min(220, pv["width"] - 2)
        by = pv["y"] + pv["height"] + 16

        def box(x, y, end_x, end_y):
            page.keyboard.down("Alt")
            try:
                page.mouse.move(x, y)
                page.mouse.down()
                page.mouse.move(end_x, end_y, steps=5)
                page.mouse.up()
            finally:
                page.keyboard.up("Alt")

        box(px, py, rx, by)
        quote = page.locator(".ex-quote-t")
        expect(quote).to_contain_text(f"{name} [框选]")
        expect(quote).to_contain_text("Preview words for selection")
        expect(page.locator("[data-preview-candidates]")).to_be_attached()

        # The first handoff opens the explainer and resizes the terminal. Select a
        # combined region using the resulting real pane geometry, not stale coordinates.
        pv = paragraph.bounding_box()
        ex = page.locator("#explainer-panel").bounding_box()
        box(ex["x"] + 16, pv["y"] + 2, pv["x"] + 175, pv["y"] + pv["height"] + 16)
        expect(quote).to_contain_text("屏幕框选")
        expect(page.locator("[data-preview-candidates]")).to_have_count(0)


def test_desktop_code_popup_claims_without_terminal_and_pulls_back(edge_workspace):
    from urllib.parse import urlsplit

    from mpworkspace.proxy.inject import inject_code_close
    from playwright.sync_api import expect

    with edge_workspace(enable=("control-panel",), proxies=True) as ws:
        page = ws.open_page()
        # The harness allocates its listeners independently. Keep the app's actual
        # offset URL and serve only the HTML expected from the editor proxy there.
        port = urlsplit(ws.url).port + 6
        html = inject_code_close(
            b'<html><body><header class="part titlebar"><div class="titlebar-left">Editor</div>'
            b'<div class="titlebar-right">Tools</div></header><p>Isolated editor fixture</p>'
            b'<script>addEventListener("message", event => { if (event.data === "ws-code-handover") '
            b'parent.postMessage("ws-code-handed", "*"); });</script></body></html>'
        )
        page.context.route(f"http://127.0.0.1:{port}/", lambda route: route.fulfill(
            status=200, content_type="text/html", body=html,
        ))
        expect_terminal_connected(page)
        page.locator("#toggle-control-panel").click()
        tab = page.locator('.cp-tabs [data-v="code"]')
        tab.click()
        editor = page.locator(".cp-codeframe")
        expect(editor).to_be_visible()
        # The proxy injects production chrome into the stub editor's title bar.
        pop = editor.content_frame.locator(".titlebar-right .ws-code-p")
        expect(pop).to_be_visible(timeout=10000)
        assert not pop.evaluate("el => el.ownerDocument.defaultView.matchMedia('(pointer: coarse)').matches")
        # Dispatch the production toolbar's pointerdown directly: this isolates
        # its desktop action from native anchor activation in the fixture frame.
        with page.expect_popup() as popup:
            pop.dispatch_event("pointerdown", {"button": 0, "pointerType": "mouse"})
        child = popup.value
        expect(child.locator("body")).to_have_class(re.compile(r"\bwin-code\b"))
        expect(child.locator(".cp-codeframe")).to_be_visible()
        expect(child.locator(".ws-terminal-viewport .xterm")).to_have_count(0)
        expect(page.locator(".cp-code")).to_be_hidden()
        expect(tab).to_have_class(re.compile(r"\bwinout\b"))
        child.evaluate("window.close = () => {}")
        tab.click()
        expect(child.locator("#window-retired")).to_be_visible()
        expect(editor).to_be_visible()
        expect_terminal_connected(page)
        # Chromium can run the shared Playwright clipboard init script twice
        # while navigating the reserved popup. No clipboard path is used here.
        ws.page_errors[:] = [error for error in ws.page_errors if error != "Cannot redefine property: clipboard"]


def test_self_hosted_terminal_font_low_dpi_and_retina(edge_workspace):
    from urllib.parse import urlsplit
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        # 1. Low-DPI (dpr=1, Linux 1080p simulation): Sarasa Term SC loads lazily by unicode-range,
        # bumps terminal fontSize to 12px (exact integer 6px ASCII / 12px CJK), enables
        # rescaleOverlappingGlyphs + customGlyphs, and avoids downloading cjk-ext prematurely.
        low_page = ws.open_second_device((1280, 720), path=None, device_scale_factor=1)
        woff_responses: list[tuple[str, int, str, str]] = []

        def record_woff(resp):
            p = urlsplit(resp.url).path
            if p.endswith(".woff2"):
                woff_responses.append((
                    p,
                    resp.status,
                    resp.headers.get("content-type", ""),
                    resp.headers.get("cache-control", ""),
                ))

        low_page.on("response", record_woff)
        low_page.add_init_script("""(() => {
          const origDefine = Object.defineProperty;
          window.__capturedTerminals = [];
          Object.defineProperty(window, 'Terminal', {
            configurable: true,
            set(ctor) {
              if (typeof ctor === 'function') {
                const Wrapped = class extends ctor {
                  constructor(opts) {
                    super(opts);
                    window.__capturedTerminals.push({ opts, term: this });
                  }
                };
                origDefine(window, 'Terminal', { configurable: true, writable: true, value: Wrapped });
              }
            },
          });
        })();""")
        low_page.goto(ws.url + "/", wait_until="domcontentloaded", timeout=15000)
        expect(low_page.locator("#terminal-main-viewport .xterm")).to_be_visible(timeout=10000)

        low_info = low_page.evaluate("""async () => {
          await document.fonts.ready;
          const cap = window.__capturedTerminals?.[0];
          const g = document.createElement('canvas').getContext('2d');
          const px = cap?.term?.options?.fontSize ?? 0;
          g.font = `${px}px ${cap?.term?.options?.fontFamily ?? ''}`;
          return {
            dpr: window.devicePixelRatio,
            fontSize: px,
            fontFamily: cap?.term?.options?.fontFamily ?? '',
            customGlyphs: cap?.term?.options?.customGlyphs ?? null,
            rescaleOverlappingGlyphs: cap?.term?.options?.rescaleOverlappingGlyphs ?? null,
            loadedRegLatin: document.fonts.check(`400 ${px}px "Sarasa Term SC"`, 'W'),
            loadedRegCjkCommon: document.fonts.check(`400 ${px}px "Sarasa Term SC"`, '中'),
            asciiWidth: g.measureText('W').width,
            cjkWidth: g.measureText('中').width,
            dotWidth: g.measureText('●').width,
            brailleWidth: g.measureText('⠋').width,
          };
        }""")
        assert low_info["dpr"] == 1
        assert low_info["fontSize"] == 12
        assert low_info["fontFamily"].startswith("'Sarasa Term SC',")
        assert low_info["customGlyphs"] is True
        assert low_info["rescaleOverlappingGlyphs"] is True
        assert low_info["loadedRegLatin"] is True
        assert low_info["loadedRegCjkCommon"] is True
        assert low_info["asciiWidth"] == 6.0
        assert low_info["cjkWidth"] == 12.0
        assert low_info["dotWidth"] == 6.0
        assert low_info["brailleWidth"] == 6.0

        diag = low_page.evaluate("() => window.__wsTerminalDiag?.()")
        assert isinstance(diag, dict) and isinstance(diag.get("main"), dict)
        assert diag["main"]["renderer"] in ("webgl2", "dom")
        assert diag["main"]["fontSize"] == 12
        assert diag["main"]["customGlyphs"] is True
        assert diag["main"]["rescaleOverlappingGlyphs"] is True

        fetched_paths = {p for p, _st, _ct, _cc in woff_responses}
        assert "/static/vendor/dist/fonts/SarasaTermSC-Regular-latin.woff2" in fetched_paths
        assert "/static/vendor/dist/fonts/SarasaTermSC-Regular-cjk-common.woff2" in fetched_paths
        assert "/static/vendor/dist/fonts/SarasaTermSC-Regular-cjk-ext.woff2" not in fetched_paths
        assert "/static/vendor/dist/fonts/SarasaTermSC-Bold-cjk-ext.woff2" not in fetched_paths
        for p, status, ctype, cache_ctrl in woff_responses:
            assert status == 200, (p, status)
            assert ctype == "font/woff2", (p, ctype)
            assert "max-age=604800" in cache_ctrl, (p, cache_ctrl)

        # Rendering a Traditional Chinese character triggers lazy cjk-ext fetch on demand.
        low_page.evaluate("""async () => {
          await document.fonts.load('400 12px "Sarasa Term SC"', '繁體');
        }""")
        fetched_after_tc = {p for p, _st, _ct, _cc in woff_responses}
        assert "/static/vendor/dist/fonts/SarasaTermSC-Regular-cjk-ext.woff2" in fetched_after_tc

        # 2. Retina (dpr=2): keeps compact fontSize=11 while still using Sarasa Term SC + rescaleOverlappingGlyphs.
        hi_page = ws.open_second_device((1280, 720), path=None, device_scale_factor=2)
        hi_page.add_init_script("""(() => {
          const origDefine = Object.defineProperty;
          window.__capturedTerminals = [];
          Object.defineProperty(window, 'Terminal', {
            configurable: true,
            set(ctor) {
              if (typeof ctor === 'function') {
                const Wrapped = class extends ctor {
                  constructor(opts) {
                    super(opts);
                    window.__capturedTerminals.push({ opts, term: this });
                  }
                };
                origDefine(window, 'Terminal', { configurable: true, writable: true, value: Wrapped });
              }
            },
          });
        })();""")
        hi_page.goto(ws.url + "/", wait_until="domcontentloaded", timeout=15000)
        expect(hi_page.locator("#terminal-main-viewport .xterm")).to_be_visible(timeout=10000)
        hi_info = hi_page.evaluate("""() => {
          const cap = window.__capturedTerminals?.[0];
          return {
            dpr: window.devicePixelRatio,
            fontSize: cap?.term?.options?.fontSize ?? 0,
            rescaleOverlappingGlyphs: cap?.term?.options?.rescaleOverlappingGlyphs ?? null,
          };
        }""")
        assert hi_info["dpr"] == 2
        assert hi_info["fontSize"] == 11
        assert hi_info["rescaleOverlappingGlyphs"] is True

        # 3. Detached non-terminal page (?win=svc) strips terminal-fonts.css and fetches zero terminal woff2 files.
        svc_page = ws.open_second_device((1000, 700), path=None, device_scale_factor=1)
        svc_woffs: list[str] = []
        svc_page.on("response", lambda r: svc_woffs.append(urlsplit(r.url).path) if "SarasaTermSC" in r.url else None)
        svc_page.goto(ws.url + "/?win=svc", wait_until="load", timeout=15000)
        assert svc_page.locator('link[href*="terminal-fonts.css"]').count() == 0
        assert svc_woffs == []

