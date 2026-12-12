"""Legacy shell invariants at the Edge input, transport, storage and layout boundaries."""

import json
from urllib.parse import urlsplit

import pytest

from _edge_harness import expect_terminal_connected


_ALIVE = "ws:alive:main"
_TIP = "#ws-quick-tip"  # The rewrite's DOM name for legacy #qtip.


def _stub_page(handler):
    body = b"<!doctype html><title>Separate loopback site</title>"
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _network_metadata(page, url, method):
    """Read the native wire headers/status, including an opaque no-cors response."""
    cdp = page.context.new_cdp_session(page)
    ids, request_headers, statuses = [], {}, {}

    def record_request(event):
        request = event["request"]
        if (request["url"], request["method"]) == (url, method):
            ids.append(event["requestId"])

    cdp.on("Network.requestWillBeSent", record_request)
    cdp.on("Network.requestWillBeSentExtraInfo", lambda e: request_headers.update({e["requestId"]: e["headers"]}))
    cdp.on("Network.responseReceivedExtraInfo", lambda e: statuses.update({e["requestId"]: e["statusCode"]}))
    cdp.send("Network.enable")
    try:
        outcome = page.evaluate(
            """async ([url, method]) => {
                try {
                  const opts = {method, mode: 'no-cors', credentials: 'include', cache: 'no-store'};
                  if (method === 'POST') opts.body = JSON.stringify({items: [{id: 'fixture', rel: 'fetchgate.md'}]});
                  const res = await fetch(url, opts);
                  return {type: res.type, status: res.status, ok: res.ok};
                } catch (err) { return {error: String(err)}; }
            }""",
            [url, method],
        )
        # The extra-info events have no ordering guarantee relative to each other.
        for _ in range(25):
            if len(ids) == 1 and ids[0] in request_headers and ids[0] in statuses:
                break
            page.wait_for_timeout(20)
        assert len(ids) == 1 and ids[0] in request_headers and ids[0] in statuses, (ids, outcome)
        headers = {k.lower(): v for k, v in request_headers[ids[0]].items()}
        return headers.get("sec-fetch-site"), statuses[ids[0]], outcome
    finally:
        cdp.detach()


@pytest.mark.parametrize(("method", "path"), [("GET", "/api/version"), ("POST", "/api/preview/stat")])
def test_fetchgate_refuses_cross_site_but_accepts_same_origin(edge_workspace, method, path):
    with edge_workspace(stub=_stub_page) as ws:
        ws.write_document("fetchgate.md")
        local = ws.open_page()
        other = ws.open_page(path=None)
        assert other.goto(f"http://localhost:{urlsplit(ws.stub_url).port}/").ok
        url = f"{ws.url}{path}?probe=fetchgate"
        site, status, result = _network_metadata(local, url, method)
        assert (site, status) == ("same-origin", 200), result
        assert result == {"type": "basic", "status": 200, "ok": True}
        site, status, result = _network_metadata(other, url, method)
        assert (site, status) == ("cross-site", 403), result


def test_fetchgate_401_shows_authbar_without_navigation(edge_workspace):
    from playwright.sync_api import expect

    password = "ephemeral-fixture-password"
    with edge_workspace(password=password) as ws:
        ws.write_document("visible.md")
        page = ws.open_page()
        page.locator("input[name=password]").fill(password)
        page.locator("form button[type=submit]").click()
        name = page.locator("button[data-rel='visible.md']")
        expect(name).to_be_visible()
        expect(page.locator("#authbar")).to_have_count(0)
        navigations = []
        page.on("framenavigated", lambda frame: navigations.append(frame.url) if frame == page.main_frame else None)
        start = page.url
        # Expire the signed browser session without navigating away from its mounted shell.
        page.context.clear_cookies()
        context = page.context
        cdp = context.new_cdp_session(page)
        challenges = []

        def request_paused(event):
            params = {"requestId": event["requestId"]}
            if event["request"]["url"].startswith(ws.url + "/"):
                cdp.send("Fetch.continueRequest", params)
            else:
                cdp.send("Fetch.failRequest", {**params, "errorReason": "BlockedByClient"})

        def cancel_auth(event):
            challenges.append(event["request"]["url"])
            cdp.send("Fetch.continueWithAuth", {
                "requestId": event["requestId"], "authChallengeResponse": {"response": "CancelAuth"},
            })

        # Replace request interception in this single-tab context so CDP can dismiss Edge's
        # native Basic prompt. Both interceptors enforce the same loopback-only boundary.
        cdp.on("Fetch.requestPaused", request_paused)
        cdp.on("Fetch.authRequired", cancel_auth)
        cdp.send("Fetch.enable", {"handleAuthRequests": True, "patterns": [{"urlPattern": "*"}]})
        context.unroute("**/*")
        try:
            with page.expect_response(lambda res: urlsplit(res.url).path == "/api/refit") as denied:
                page.locator("#term-refit").click()
            assert denied.value.status == 401 and denied.value.url in challenges, challenges
            banner = page.locator("#authbar")
            expect(banner).to_be_visible()
            expect(banner.get_by_role("link")).to_have_attribute("href", "/login")
            assert page.url == start and not navigations, navigations
        finally:
            context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(ws.url + "/")
                          else route.abort("blockedbyclient"))
            cdp.detach()


def _terminal_url(url):
    return urlsplit(url).path == "/ws"


# The 1:1 UI restore removed the #ws-status badge; these assert the session states it rendered.
def _expect_terminal_evicted(page):
    """"Evicted": the server closed the lease with 4409 and the shell offers its reclaim button."""
    from playwright.sync_api import expect

    expect(page.locator("#term-reclaim")).to_be_visible()
    codes = page.evaluate("() => __edgeCloses.filter(c => new URL(c.url).pathname === '/ws').map(c => c.code)")
    assert codes and codes[-1] == 4409, codes
    assert page.evaluate("() => __edgeSockets.every(s => new URL(s.url).pathname !== '/ws'"
                         " || s.readyState === WebSocket.CLOSED)")


def _expect_terminal_connecting(page):
    """"Connecting": no open /ws socket (closed or still handshaking), not evicted, PTY-dead or auth-expired."""
    from playwright.sync_api import expect

    page.wait_for_function("""() => __edgeSockets.filter(s => new URL(s.url).pathname === '/ws')
        .every(s => s.readyState === WebSocket.CONNECTING || s.readyState === WebSocket.CLOSED)""")
    expect(page.locator("#term-reclaim")).to_be_hidden()
    expect(page.locator("#authbar")).to_have_count(0)


def _set_visibility(page, state):
    page.evaluate(
        """state => {
          Object.defineProperty(document, 'visibilityState', {configurable: true, value: state});
          Object.defineProperty(document, 'hidden', {configurable: true, value: state === 'hidden'});
          document.dispatchEvent(new Event('visibilitychange'));
        }""",
        state,
    )


_HIDDEN_ON_LOAD = """Object.defineProperties(document, {
  visibilityState: {configurable: true, value: 'hidden'},
  hidden: {configurable: true, value: true},
});"""


def test_hidden_boot_does_not_take_active_terminal_until_visible(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        owner = ws.open_page()
        expect_terminal_connected(owner)
        hidden = ws.open_page(path=None)
        hidden.add_init_script(_HIDDEN_ON_LOAD)
        attempts = []
        hidden.on("websocket", lambda socket: attempts.append(socket.url) if _terminal_url(socket.url) else None)
        hidden.goto(ws.url + "/")
        hidden.wait_for_function("key => JSON.parse(localStorage.getItem(key))?.vis === 'hidden'", arg=_ALIVE)
        assert hidden.evaluate("document.hidden") is True
        # Give asynchronous startup an opportunity to create the socket, not just render HTML.
        hidden.wait_for_timeout(750)
        assert not attempts, attempts
        expect_terminal_connected(owner)
        with hidden.expect_websocket(lambda socket: _terminal_url(socket.url)):
            _set_visibility(hidden, "visible")
        expect_terminal_connected(hidden)
        _expect_terminal_evicted(owner)


def test_background_terminal_defers_transport_reconnect_until_visible(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        page = ws.open_page(path=None)
        cdp = page.context.new_cdp_session(page)
        attempts, closes = {}, []
        cdp.on("Network.webSocketCreated", lambda event: attempts.update({event["requestId"]: event["url"]})
               if _terminal_url(event["url"]) else None)
        cdp.on("Network.webSocketClosed", lambda event: closes.append(event["requestId"]))
        cdp.send("Network.enable")
        try:
            page.goto(ws.url + "/")
            expect_terminal_connected(page)
            [initial] = attempts
            _set_visibility(page, "hidden")
            # Close the real established browser socket, not an eviction (4409), which never
            # enters recovery. Confirm the same connection closed via the browser network domain.
            count = page.evaluate(
                """() => {
                  const live = window.__edgeSockets.filter(ws =>
                    ws.readyState === WebSocket.OPEN && new URL(ws.url).pathname === '/ws');
                  if (live.length === 1) live[0].close(1000);
                  return live.length;
                }""",
            )
            assert count == 1, count
            _expect_terminal_connecting(page)
            assert initial in closes, (initial, closes)
            # Exceeds the first retry (250 ms); retries can only back off after a new attempt.
            page.wait_for_timeout(1200)
            assert list(attempts) == [initial], attempts
            with page.expect_websocket(lambda socket: _terminal_url(socket.url)):
                _set_visibility(page, "visible")
            expect_terminal_connected(page)
            assert len(attempts) == 2, attempts
        finally:
            cdp.detach()


def test_hidden_page_defers_stale_asset_reload(edge_workspace):
    with edge_workspace() as ws:
        page = ws.open_page(path=None)
        page.add_init_script(_HIDDEN_ON_LOAD)
        versions, navigations = [], []
        page.on("framenavigated", lambda frame: navigations.append(frame.url) if frame == page.main_frame else None)

        def stale_version(route):
            versions.append(route.request.url)
            route.fulfill(json={"v": "new-fixture-version"})

        page.route("**/api/version", stale_version)
        page.goto(ws.url + "/")
        page.wait_for_function("key => JSON.parse(localStorage.getItem(key))?.vis === 'hidden'", arg=_ALIVE)
        assert page.evaluate("window.__ASSET_V") not in (None, "new-fixture-version")
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        _set_visibility(page, "hidden")
        page.wait_for_timeout(750)
        assert not versions and navigations == [ws.url + "/"], (versions, navigations)
        # Positive control: restore visibility, then require the stale response to surface as
        # either the update banner (if the terminal has connected) or an actual idle reload.
        with page.expect_response(lambda res: urlsplit(res.url).path == "/api/version") as checked:
            _set_visibility(page, "visible")
        assert checked.value.status == 200
        for _ in range(60):
            if len(navigations) > 1 or page.locator("#ws-update-bar").is_visible():
                break
            page.wait_for_timeout(50)
        assert len(navigations) > 1 or page.locator("#ws-update-bar").is_visible(), (versions, navigations)


def test_version_response_does_not_reload_page_hidden_mid_check(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        page = ws.open_page(path=None)
        page.add_init_script(_HIDDEN_ON_LOAD)
        hits, navigations = [], []
        page.on("framenavigated", lambda frame: navigations.append(frame.url) if frame == page.main_frame else None)

        def stale_after_hiding(route):
            hits.append(route.request.url)
            _set_visibility(page, "hidden")
            route.fulfill(json={"v": "changed-during-version-check"})

        page.route("**/api/version", stale_after_hiding)
        page.goto(ws.url + "/")
        page.wait_for_function("key => JSON.parse(localStorage.getItem(key))?.vis === 'hidden'", arg=_ALIVE)
        _expect_terminal_connecting(page)
        # A focus check needs a visible document but does not itself resume the terminal. Hold
        # the response until hidden again, so it reaches the idle reload decision, not the early gate.
        with page.expect_response(lambda res: urlsplit(res.url).path == "/api/version") as checked:
            page.evaluate(
                """() => {
                  Object.defineProperties(document, {
                    visibilityState: {configurable: true, value: 'visible'},
                    hidden: {configurable: true, value: false},
                  });
                  window.dispatchEvent(new Event('focus'));
                }""",
            )
        assert checked.value.json() == {"v": "changed-during-version-check"}
        page.wait_for_timeout(750)
        assert page.evaluate("document.hidden") is True
        assert len(hits) == 1 and navigations == [ws.url + "/"], (hits, navigations)
        expect(page.locator("#ws-update-bar")).to_be_hidden()


def _heartbeat(page):
    return page.evaluate("key => JSON.parse(localStorage.getItem(key))", _ALIVE)


def _exit_records(ws):
    path = ws.state / "exits.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


@pytest.mark.parametrize(
    ("visibility", "pdf"), [("visible", False), ("hidden", False), ("visible", True)],
    ids=["foreground", "background", "pdf-page-count"],
)
def test_exitreport_records_stale_unclean_renderer_once(edge_workspace, visibility, pdf):
    from playwright.sync_api import Error, expect

    with edge_workspace() as ws:
        name = "crash-snapshot.pdf" if pdf else "crash-snapshot.md"
        ws.write_document(name, "Document displayed before a renderer crash")
        page = ws.open_page()
        page.locator(f"button[data-rel='{name}']").click()
        expect(page.locator("[data-role='preview-title']")).to_have_text(name)
        if pdf:
            expect(page.locator("[data-role='preview-pages']")).to_have_text("1 页")
        page.wait_for_function(
            "([key, file]) => { const row = JSON.parse(localStorage.getItem(key));"
            " return row?.file === file && row.beats >= 2 && row.clean === false; }",
            arg=[_ALIVE, name],
        )
        _set_visibility(page, visibility)
        before = _heartbeat(page)
        assert before["vis"] == visibility and before["file"] == name
        assert before["clean"] is False and before["last"] > before["start"], before
        assert _exit_records(ws) == []
        # Chromium's diagnostic URL deliberately crashes this isolated tab's renderer. Unlike a
        # raw Page.crash CDP call, the navigation command has a bounded wait for a reply.
        with page.expect_event("crash", timeout=5000):
            try:
                page.goto("chrome://crash", timeout=3000)
            except Error as exc:
                if not any(word in str(exc).lower() for word in ("crash", "net::err_aborted")):
                    raise

        # Restart real Edge on the same persistent profile. Read the saved heartbeat before
        # startup overwrites it; shift only Date.now for the staleness checks, not the timers.
        reopened = ws.restart_page(path=None)
        reopened.add_init_script(f"""(() => {{
          if (location.origin !== {json.dumps(ws.url)}) return;
          const nativeNow = Date.now.bind(Date);
          const offset = location.search === '?after-clean-exit' ? 30000 : 13000;
          Date.now = () => nativeNow() + offset;
          window.__previousHeartbeat = localStorage.getItem({json.dumps(_ALIVE)});
        }})();""")
        with reopened.expect_response(lambda res: urlsplit(res.url).path == "/api/diag/exit") as reported:
            reopened.goto(ws.url + "/", wait_until="domcontentloaded", timeout=8000)
        assert reported.value.status == 200 and reported.value.request.method == "POST"
        assert json.loads(reopened.evaluate("window.__previousHeartbeat")) == before
        [record] = _exit_records(ws)
        for field in ("start", "last", "vis", "file", "beats"):
            assert record[field] == before[field], (field, record, before)
        assert record["gap"] >= 12, record
        fresh = _heartbeat(reopened)
        assert fresh["start"] > before["start"] and fresh["clean"] is False, fresh
        # A real navigation delivers pagehide. Return only after the clean record is stale, so the
        # fresh-peer rule cannot accidentally hide a missing clean marker.
        reopened.goto(ws.url + "/?after-clean-exit", wait_until="domcontentloaded", timeout=8000)
        expect_terminal_connected(reopened)
        previous = json.loads(reopened.evaluate("window.__previousHeartbeat"))
        assert previous["start"] == fresh["start"] and previous["clean"] is True, previous
        assert reopened.evaluate("Date.now()") - previous["last"] >= 12_000, previous
        assert len(_exit_records(ws)) == 1, _exit_records(ws)
        if pdf:
            assert before.get("pages_total") == record.get("pages_total") == 1, (before, record)


def _hover_tip(page, target, title, *, changed_title=None):
    from playwright.sync_api import expect

    expect(target).to_be_visible()
    expect(target).to_have_attribute("title", title, timeout=1000)
    # Timestamp a trusted browser pointerover and the actual DOM transition, not the host RPCs.
    target.evaluate(
        """(el, selector) => {
          window.__tipTiming = {};
          el.addEventListener('pointerover', event => {
            window.__tipTiming = {start: performance.now(), trusted: event.isTrusted, type: event.pointerType};
          }, {once: true});
          const observer = new MutationObserver(() => {
            const tip = document.querySelector(selector);
            if (tip && !tip.hidden && window.__tipTiming.start !== undefined) {
              window.__tipTiming.elapsed = performance.now() - window.__tipTiming.start;
              observer.disconnect();
            }
          });
          observer.observe(document.body, {childList: true, subtree: true, attributes: true, attributeFilter: ['hidden']});
        }""",
        _TIP,
    )
    target.hover()
    tip = page.locator(_TIP)
    expect(tip).to_be_visible(timeout=1500)
    expect(tip).to_have_text(title)
    timing = page.evaluate("window.__tipTiming")
    assert timing["trusted"] and timing["type"] == "mouse" and timing["elapsed"] <= 350, timing
    expect(target).to_have_attribute("title", "")
    if changed_title is not None:
        target.evaluate("(el, value) => el.setAttribute('title', value)", changed_title)
    page.mouse.move(2, 2)
    expect(tip).to_be_hidden()
    expect(target).to_have_attribute("title", title if changed_title is None else changed_title)


@pytest.mark.parametrize("truncated", [False, True], ids=["short", "truncated"])
def test_qtip_file_names_use_fast_tooltip(edge_workspace, truncated):
    from playwright.sync_api import expect

    title = ("long-fixture-document-name-" * 4 if truncated else "short") + ".txt"
    with edge_workspace() as ws:
        (ws.docs / title).write_text("Tooltip fixture.\n", encoding="utf-8")
        page = ws.open_page()
        name = page.locator(f"button[data-rel='{title}'] .ws-file-name")
        expect(name).to_be_visible()
        assert name.evaluate("el => el.scrollWidth > el.clientWidth + 1") is truncated
        _hover_tip(page, name, title)


@pytest.mark.parametrize("truncated", [False, True], ids=["short", "truncated"])
def test_qtip_recent_session_titles_use_fast_tooltip(edge_workspace, truncated):
    from playwright.sync_api import expect

    title = "A long synthetic session title for a narrow sidebar " * 3 if truncated else "A short title"
    title = title.strip()
    with edge_workspace() as ws:
        page = ws.open_page(path=None)
        projects = [{"rel": "project", "name": "Project", "mtime": 0, "title": title}]
        page.route("**/api/sessions", lambda route: route.fulfill(json={"projects": projects}))
        page.goto(ws.url + "/")
        session = page.locator(".ws-sessions-title")
        expect(session).to_have_text(title)
        assert session.evaluate("el => el.scrollWidth > el.clientWidth + 1") is truncated
        _hover_tip(page, session, title)


def test_qtip_button_restores_title_without_overwriting_new_value(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        page = ws.open_page()
        expect_terminal_connected(page)
        button = page.locator("#term-refit")
        title = button.get_attribute("title")
        assert title
        _hover_tip(page, button, title)
        _hover_tip(page, button, title, changed_title="Updated by the application")


@pytest.mark.parametrize("surface", ["touch", "iframe"])
def test_qtip_leaves_touch_and_iframe_native_titles_alone(edge_workspace, surface):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        page = ws.open_mobile_page() if surface == "touch" else ws.open_page()
        expect_terminal_connected(page)
        if surface == "touch":
            target = page.locator("#term-refit")
            pointer = target.evaluate_handle(
                """el => {
                  let seen;
                  el.addEventListener('pointerover', e => {
                    seen = {trusted: e.isTrusted, type: e.pointerType, title: el.title};
                  }, {once: true});
                  return () => seen;
                }""",
            )
            title = target.get_attribute("title")
            assert title
            target.tap()
            assert pointer.evaluate("get => get()") == {"trusted": True, "type": "touch", "title": title}
        else:
            # A fixture iframe supplies only an accessible title and a hit target.
            page.evaluate(
                """() => {
                  const frame = document.createElement('iframe');
                  frame.id = 'tooltip-frame'; frame.title = 'Accessible frame name';
                  frame.style.cssText = 'position:fixed;left:430px;top:300px;width:240px;height:160px;z-index:50';
                  document.body.append(frame);
                }""",
            )
            target = page.locator("#tooltip-frame")
            title = "Accessible frame name"
            at = _wheel_hit(target)
            assert at["hit"], at
            page.mouse.move(at["x"], at["y"])
        page.wait_for_timeout(400)
        expect(page.locator(_TIP)).to_be_hidden()
        expect(target).to_have_attribute("title", title)


def _wheel_hit(target):
    return target.evaluate(
        """el => {
          const r = el.getBoundingClientRect();
          const x = r.left + Math.min(r.width / 2, 12), y = r.top + r.height / 2;
          return {x, y, hit: el.contains(document.elementFromPoint(x, y))};
        }""",
    )


def _wheel(page, at, dx, dy, *, shift=False):
    assert at["hit"], at
    # Chromium can latch a series of wheel events to its first target/scrollability.
    # Start a new gesture for each policy probe, including after changing overflow.
    page.wait_for_timeout(500)
    n = page.evaluate("window.__wheelLog.length")
    page.mouse.move(at["x"], at["y"])
    if shift:
        page.keyboard.down("Shift")
    try:
        page.mouse.wheel(dx, dy)
    finally:
        if shift:
            page.keyboard.up("Shift")
    page.wait_for_function("n => window.__wheelLog.length > n", arg=n, timeout=2000)
    event = page.evaluate("window.__wheelLog.at(-1)")
    assert event["trusted"] and event["shift"] is shift, event
    return event["prevented"]


def _observe_wheel(page):
    page.evaluate(
        """() => {
          window.__wheelLog = [];
          document.addEventListener('wheel', e => window.__wheelLog.push({
            trusted: e.isTrusted, prevented: e.defaultPrevented, shift: e.shiftKey,
          }), {passive: true});
        }""",
    )


@pytest.mark.parametrize("selector", ["#pvstrip.ws-strip", ".ws-topbar"], ids=["strip", "topbar"])
def test_hwheel_vertical_wheel_scrolls_overflowing_shell_bar(edge_workspace, selector):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        is_strip = selector.startswith("#pvstrip")
        names = ["short.md", *(f"Long-fixture-preview-document-{i}.md" for i in range(7))] if is_strip else []
        for name in names:
            ws.write_document(name)
        page = ws.open_page()
        expect_terminal_connected(page)
        bar = page.locator(selector)
        _observe_wheel(page)
        if is_strip:
            open_buttons = bar.locator("[data-action='select-open-file']")

            def open_document(name):
                page.locator(f"button[data-rel='{name}']").click()
                expect(page.locator("[data-role='preview-title']")).to_have_text(name)

            open_document(names[0])
            expect(open_buttons).to_have_count(1)
            probe = open_buttons.first
        else:
            # Supply only child geometry. Hold the grid item width at the viewport so a
            # wide child overflows it rather than widening it; leave scroll policy untouched.
            bar.evaluate(
                """el => {
                  el.style.maxWidth = '100vw';
                  const probe = document.createElement('button');
                  probe.type = 'button'; probe.id = 'overflow-fixture'; probe.textContent = 'Overflow fixture';
                  probe.style.cssText = 'flex:0 0 auto; min-width:40px; text-align:left';
                  el.prepend(probe);
                }""",
            )
            probe = bar.locator("#overflow-fixture")
        assert bar.evaluate("el => el.scrollWidth <= el.clientWidth + 1"), selector
        assert _wheel(page, _wheel_hit(probe), 0, 120) is False
        if is_strip:
            for name in names[1:]:
                open_document(name)
            expect(open_buttons).to_have_count(len(names))
        else:
            probe.evaluate("el => { el.style.minWidth = '1800px'; }")
        geometry = bar.evaluate("el => { el.scrollLeft = 0; return {width: el.clientWidth, scrollWidth: el.scrollWidth, overflow: getComputedStyle(el).overflowX}; }")
        assert geometry["scrollWidth"] > geometry["width"] + 1, (selector, geometry)
        assert _wheel(page, _wheel_hit(probe), 0, 120) is True
        wanted = min(100, geometry["scrollWidth"] - geometry["width"] - 1)
        page.wait_for_function("([s, min]) => document.querySelector(s).scrollLeft >= min", arg=[selector, wanted], timeout=2000)
        right = bar.evaluate("el => el.scrollLeft")
        assert _wheel(page, _wheel_hit(bar), 0, -120) is True
        page.wait_for_function("([s, x]) => document.querySelector(s).scrollLeft < x", arg=[selector, right], timeout=2000)
        assert _wheel(page, _wheel_hit(bar), 120, 10) is False
        assert _wheel(page, _wheel_hit(bar), 0, 120, shift=True) is False


def test_hwheel_leaves_normal_file_list_vertical_scroll_alone(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        for i in range(80):
            ws.write_document(f"file-{i:02d}.md")
        page = ws.open_page()
        files = page.locator("#files-pane [role=listbox]")
        expect(files.locator("[role=option]")).to_have_count(80)
        assert files.evaluate("el => el.scrollHeight > el.clientHeight + 1")
        _observe_wheel(page)
        assert _wheel(page, _wheel_hit(files), 0, 300) is False
        page.wait_for_function("document.querySelector('#files-pane [role=listbox]').scrollTop > 50", timeout=2000)


@pytest.mark.parametrize("mobile", [False, True], ids=["desktop", "touch"])
def test_btnradius_computed_tiers_and_shell_rows(edge_workspace, mobile):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        page = ws.open_mobile_page() if mobile else ws.open_page()
        expect_terminal_connected(page)
        tiers = {"xs": (20, 5), "sm": (26, 6), "md": (32, 7), "lg": (44, 10)}
        actual = page.evaluate(
            """tiers => {
              const root = getComputedStyle(document.documentElement);
              function measure(el) {
                const c = getComputedStyle(el);
                return [el.getBoundingClientRect().height, c.borderTopLeftRadius, c.borderTopRightRadius,
                  c.borderBottomLeftRadius, c.borderBottomRightRadius];
              }
              const samples = document.createElement('div');
              document.body.append(samples);
              const tokens = Object.fromEntries(tiers.map(tier => {
                const button = document.createElement('button');
                button.className = `ws-btn ctl-${tier}`;
                button.textContent = tier;
                samples.append(button);
                return [tier, {height: root.getPropertyValue(`--ctl-${tier}-h`).trim(),
                  radius: root.getPropertyValue(`--ctl-${tier}-r`).trim(), box: measure(button)}];
              }));
              samples.remove();
              const toolbar = [...document.querySelectorAll('#terminal-pane > .ws-pane-header button:not([hidden])')];
              const topbar = [...document.querySelectorAll('#winstrip-trigger, #pvstrip-trigger')];
              const keys = [...document.querySelectorAll('.ws-keybar > button')].filter(el => el.getBoundingClientRect().height);
              return {tokens, toolbar: toolbar.map(measure), topbar: topbar.map(measure), keys: keys.map(measure)};
            }""",
            list(tiers),
        )
        by_height = {h: [f"{r}px"] * 4 for h, r in tiers.values()}
        for tier, (height, radius) in tiers.items():
            assert actual["tokens"][tier] == {
                "height": f"{height}px", "radius": f"{radius}px", "box": [height, *by_height[height]],
            }, (tier, actual["tokens"][tier])
        assert len(actual["toolbar"]) >= 2 and len(actual["topbar"]) == 2, actual
        for row in ("toolbar", "topbar"):
            assert len({x[0] for x in actual[row]}) == 1, (row, actual[row])
            for height, *corners in actual[row]:
                assert corners == by_height.get(height), (row, height, corners)
        if mobile:
            assert len(actual["keys"]) > 1, actual
            assert all(key == [44, *by_height[44]] for key in actual["keys"]), actual["keys"]
            for row in ("toolbar", "topbar"):
                assert all(box[0] in (32, 44) for box in actual[row]), (row, actual[row])
