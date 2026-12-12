"""Real Edge E2E: detached panel windows are their own pages and reload without a round trip.

1. A detached window (?win=svc|code|explain) is window.html: no workspace layout exists in it at
   any frame, and the panel stylesheet is already applied when the document is parsed.
2. Reloading a detached explainer never docks the panel back into the main window (the main
   terminal keeps its width, so tmux is not resized twice).
3. Closing the detached window does hand the panel back to the main window.
"""

from __future__ import annotations

FRAME_SAMPLER = r"""(() => {
  const t0 = performance.now();
  const log = [];
  window.__frames = log;
  const snap = (tag) => {
    const ids = {};
    for (const id of ['files-pane', 'terminal-pane', 'preview-pane', 'tabs', 'explainer-panel', 'control-panel-pane']) {
      const el = document.getElementById(id);
      if (!el) continue;
      const r = el.getBoundingClientRect();
      ids[id] = r.width > 0 && r.height > 0;
    }
    const sheets = [...document.styleSheets].map((s) => (s.href || '').split('?')[0].split('/').pop()).filter(Boolean);
    log.push({ t: Math.round(performance.now() - t0), tag, body: document.body ? document.body.className : null, ids, sheets });
  };
  document.addEventListener('DOMContentLoaded', () => snap('dcl'));
  const tick = () => { snap('raf'); if (performance.now() - t0 < 2500) requestAnimationFrame(tick); };
  requestAnimationFrame(tick);
})();"""

MAIN_WATCH = """() => {
  window.__mainEvents = [];
  const ex = document.getElementById('explainer-panel');
  const term = document.getElementById('terminal-pane');
  const record = () => window.__mainEvents.push({
    exVisible: ex.getBoundingClientRect().width > 0,
    popped: document.body.classList.contains('ex-popped'),
    termW: Math.round(term.getBoundingClientRect().width),
  });
  const obs = new MutationObserver(record);
  obs.observe(ex, { attributes: true, attributeFilter: ['hidden'] });
  obs.observe(document.body, { attributes: true, attributeFilter: ['class'] });
  new ResizeObserver(record).observe(term);
}"""


def _assert_panel_only(frames: list[dict], panel_id: str, stylesheet: str) -> None:
    assert frames, "no frames sampled"
    for frame in frames:
        for main_only in ("files-pane", "terminal-pane", "preview-pane", "tabs"):
            assert main_only not in frame["ids"], (main_only, frame)
        assert frame["body"] is None or "win" in frame["body"].split(), frame
    parsed = [f for f in frames if f["tag"] == "dcl"]
    assert parsed and stylesheet in parsed[0]["sheets"], (stylesheet, parsed)
    assert any(f["ids"].get(panel_id) for f in frames), (panel_id, frames[-1])


def test_edge_detached_windows_are_standalone_and_reload_without_round_trip(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(enable=("explainer", "control-panel")) as ws:
        main = ws.open_page((1440, 900))
        main.context.add_init_script(FRAME_SAMPLER)
        expect(main.locator("#terminal-main-viewport .xterm")).to_be_visible(timeout=10000)

        # --- Service window: its own page from the first frame, control-panel.css parsed with the document.
        main.locator("#toggle-control-panel").click()
        expect(main.locator("#svcpop")).to_be_visible(timeout=10000)
        with main.expect_popup() as svc_info:
            main.locator("#svcpop").click()
        svc = svc_info.value
        expect(svc.locator("#control-panel-pane")).to_be_visible(timeout=10000)
        svc.wait_for_timeout(300)
        _assert_panel_only(svc.evaluate("() => window.__frames"), "control-panel-pane", "control-panel.css")
        svc.reload(wait_until="load")
        expect(svc.locator("#control-panel-pane")).to_be_visible(timeout=10000)
        svc.wait_for_timeout(300)
        _assert_panel_only(svc.evaluate("() => window.__frames"), "control-panel-pane", "control-panel.css")
        expect(main.locator("#control-panel-pane")).to_be_hidden()

        # --- Explainer window: pop out, then reload it while watching the main window.
        main.locator("#toggle-explainer").click()
        expect(main.locator("#expop")).to_be_visible(timeout=10000)
        with main.expect_popup() as ex_info:
            main.locator("#expop").click()
        ex = ex_info.value
        expect(ex.locator("#explainer-panel")).to_be_visible(timeout=10000)
        expect(main.locator("#explainer-panel")).to_be_hidden(timeout=5000)
        main.wait_for_timeout(500)
        _assert_panel_only(ex.evaluate("() => window.__frames"), "explainer-panel", "explainer.css")

        main.evaluate(MAIN_WATCH)
        width_before = main.evaluate("() => Math.round(document.getElementById('terminal-pane').getBoundingClientRect().width)")
        for _ in range(2):
            ex.reload(wait_until="load")
            expect(ex.locator("#explainer-panel")).to_be_visible(timeout=10000)
            main.wait_for_timeout(1800)  # past both unload grace periods
        events = main.evaluate("() => window.__mainEvents")
        assert not any(e["exVisible"] for e in events), events
        assert all(e["termW"] == width_before for e in events), (width_before, events)
        expect(main.locator("#explainer-panel")).to_be_hidden()
        expect(main.locator("#exback")).to_be_visible()

        # --- Closing the detached explainer hands the panel back to the main window.
        ex.close()
        expect(main.locator("#explainer-panel")).to_be_visible(timeout=5000)
        expect(main.locator("#exback")).to_be_hidden()

        assert not ws.page_errors, ws.page_errors
