"""Real Edge contracts for the service panel and the exclusive editor overlay."""
from __future__ import annotations

from collections import Counter
import hashlib
import importlib.util
import json
import re
import time
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

import _edge_harness


_WORKBENCH = b"""<!doctype html><html><head><title>Isolated editor</title></head><body>
<header class="part titlebar" style="display:flex;justify-content:space-between;height:40px"><div class="titlebar-left">Editor</div>
<div class="titlebar-right">Tools</div></header>
<div id="vscode-workbench-web-configuration"
     data-settings='{"configurationDefaults":{"editor.tabSize":2}}'></div>
<script type="module" src="/static/workbench/workbench.js"></script>
<script>
addEventListener('message', event => {
  if (event.source !== parent || event.data !== 'ws-code-handover' || !window.delayHandover) return;
  event.stopImmediatePropagation();
  setTimeout(() => {
    parent.postMessage('ws-code-handed', '*');
    document.body.dataset.lateHandover = 'sent';
  }, 1250);
});
</script></body></html>"""


def _send(request, body, *, status=200, content_type="application/json"):
    if not isinstance(body, bytes):
        body = json.dumps(body).encode()
    request.send_response(status)
    request.send_header("Content-Type", content_type)
    request.send_header("Cache-Control", "no-store")
    request.send_header("Content-Length", str(len(body)))
    request.end_headers()
    if request.command != "HEAD":
        request.wfile.write(body)


class _Services:
    """Only upstreams are stubbed; Workspace API handlers and editor proxy run unchanged."""

    def __init__(self):
        self.hits = Counter()
        self.files = {}

    def __call__(self, request):
        url = urlsplit(request.path)
        self.hits[request.command, request.path] += 1
        if url.path == "/__routes":
            _send(request, {
                "routes": {"reasoning": [
                    {"model": "fixture-a", "order": 1, "provider": "anthropic", "channel": "antigravity"},
                    {"model": "fixture-b", "order": 2, "provider": "gemini", "channel": "aistudio"},
                ]},
                "cooldowns": {"fixture-b": time.time() + 120},
                "channel_breakers": {"antigravity": {"reason": "fixture quota", "latched": True}},
                "context": {"candidates": {"fixture-a": {"upstream": "antigravity/model-a", "input_budget": 100000}}},
                "compaction": {"available": True, "file": {"sha256": "old-live"}},
                "agy_safety_sentinel": {"available": True, "channel": "antigravity", "file": {"sha256": "old-live"},
                                        "runtime": {"running": True, "log_readable": True}},
            })
        elif url.path == "/__cpa/cooldowns":
            _send(request, {"available": True, "by_candidate": {"fixture-a": [
                {"scope": "model", "label": "fixture CPA", "remaining_seconds": 85},
            ]}})
        elif url.path == "/__catalog":
            rows = yaml.safe_load(self.files["routes_file"].read_text())["routes"]
            _send(request, {"raw_routes": rows, "models": [], "tiers": ["low", "medium", "high", "xhigh", "max"]})
        elif url.path == "/__perf":
            query = parse_qs(url.query)
            kind = query.get("kind", ["request"])[0]
            attempt = {"attempt_no": 2, "channel": "fallback-channel", "candidate": "fallback-candidate"}
            _send(request, {"available": True, "window": "1h", "kind": kind, "since": time.time() - 3600,
                            "until": time.time(), "summary": {"samples": 1, "success": 1, "metrics": {}},
                            "groups": [{"route": "reasoning", "samples": 1, "metrics": {}}],
                            "rows": [{"request_id": "fixture-request", "status": "ok", "total_ms": 42,
                                      "route": "reasoning", **(attempt if kind == "attempt" else {})}]})
        elif url.path == "/api/logs/histogram":
            _send(request, {"requests": 7 * self.hits[request.command, request.path]})
        elif url.path == "/fixture-react-redux.js":
            # Stand-ins for React 19's DevTools handshake and an RTK Query store shaped like the
            # live Bifrost bundle (reducerPath `api`, provided.keys, subscriptions). The page holds
            # no refresh code: only the proxy-injected hook can refetch it.
            _send(request, b"""
const params = new URLSearchParams(location.search);
const filters = params.has('fixed') ? {start_time: '1000', end_time: '4600', provider: 'fixture'}
  : {period: '1h', provider: 'fixture'};
const key = `getLogsHistogram(${JSON.stringify({filters})})`;
let state = {api: {config: {reducerPath: 'api'},
  queries: {[key]: {status: 'uninitialized', endpointName: 'getLogsHistogram', originalArgs: {filters}}},
  subscriptions: {[key]: {r1: {}}},
  provided: {tags: {Logs: {__internal_without_id: [key]}}, keys: {[key]: [{type: 'Logs'}]}}}};
window.__actions = [];
const store = {
  getState: () => state,
  subscribe: () => () => {},
  dispatch(action) {
    window.__actions.push(action);
    if (action.type === 'api/invalidateTags' && action.payload.some((t) => t.type === 'Logs')) load();
    return action;
  },
};
const patch = (q) => { state = {api: {...state.api, queries: {[key]: {...state.api.queries[key], ...q}}}}; };
async function load() {
  patch({status: 'pending'});
  const data = await (await fetch('/api/logs/histogram?' + new URLSearchParams(filters))).json();
  document.querySelector('path').setAttribute('d', `M0 0 L20 ${data.requests}`);
  patch({status: 'fulfilled'});
}
const hook = window.__REACT_DEVTOOLS_GLOBAL_HOOK__;
const renderer = hook.inject({rendererPackageName: 'react-dom'});
const provider = params.has('nostore') ? {children: null} : {store, children: null};
const root = {current: {memoizedProps: null, sibling: null,
  child: {memoizedProps: {children: null}, sibling: null, child: {memoizedProps: provider, child: null, sibling: null}}}};
await load();
hook.onCommitFiberRoot(renderer, root, undefined, false);
document.body.dataset.fixture = params.toString();
""", content_type="text/javascript")
        elif url.path == "/workspace/dashboard" and "refresh-fixture" in parse_qs(url.query):
            _send(request, b'<!doctype html><html><head><title>Bifrost fixture</title>'
                  b'<script type="module" src="/fixture-react-redux.js"></script></head>'
                  b'<body><svg><path></path></svg></body></html>', content_type="text/html")
        elif url.path == "/api/logs/dashboard":
            query = parse_qs(url.query)
            start, end = query["start_time"][0], query["end_time"][0]
            bucket = {"timestamp": start, "total_requests": 2}
            series = {key: {"bucket_size_seconds": 600, "buckets": [{**bucket, **extra}]}
                      for key, extra in {"throughput": {"tokens_per_second": 12.5, "total_completion_tokens": 25},
                                         "latency": {"avg_latency": 42.5, "p90_latency": 62, "p95_latency": 68.1,
                                                     "p99_latency": 75}}.items()}
            _send(request, {"meta": {"start_time": start, "end_time": end, "bucket_size_seconds": 600},
                            "overview": series})
        elif url.path == "/api/hosts":
            _send(request, {"hosts": [{"alias": "fixture-host", "label": "Fixture host", "resolved": True}]})
        elif url.path == "/api/hosts/stats":
            sample = self.hits[request.command, request.path]
            _send(request, {"hosts": [{"alias": "fixture-host", "label": "Fixture host", "state": "ok", "ms": 19,
                                     "cpu": 50 + sample, "ncpu": 8, "load": [1, 2, 3],
                                     "mem": {"used_kb": 2048, "total_kb": 8192}}]})
        elif url.path == "/api/vpnbox/status":
            _send(request, {"t": time.time(), "tunnels": [{"name": "fixture-tunnel", "state": "up", "remaining_s": 3600}]})
        elif url.path == "/api/colab/status":
            now = time.time()
            _send(request, {"t": now, "state": "running", "balance": 29.5, "rate_hr": 2,
                            "sessions": [{"name": "fixture-runtime", "hardware": "Fixture GPU", "variant": "GPU"}],
                            "trend": {"range": parse_qs(url.query).get("range", ["24h"])[0],
                                      "spent": {"1h": 2.5, "24h": 7.2},
                                      "points": [[now - 3600, 32, 1], [now - 1800, 31, 2], [now, 29.5, 3]]}})
        elif url.path == "/v1/policy/status":
            _send(request, {})
        elif url.path == "/editor/static/workbench/workbench.js":
            _send(request, b"""window.editorDefaults = JSON.parse(document.querySelector(
              '#vscode-workbench-web-configuration').dataset.settings).configurationDefaults;
              document.body.dataset.booted = 'yes';""", content_type="text/javascript")
        elif url.path == "/editor/":
            _send(request, _WORKBENCH, content_type="text/html")
        elif url.path in {"/", "/management.html", "/workspace/dashboard"}:
            _send(request, b"<!doctype html><html><head><title>Service fixture</title></head>"
                  b"<body><h1>Isolated service</h1></body></html>", content_type="text/html")
        else:
            _send(request, {"error": "no fixture for this endpoint"}, status=404)


def _service_workspace(edge_workspace, monkeypatch, services, *, documents=False):
    # Chromium may run a context init script twice in the same popup window.
    # Guard the harness instrumentation before the app runs; never filter errors.
    init = _edge_harness._INIT
    monkeypatch.setattr(_edge_harness, "_INIT", "if (!Object.hasOwn(window, '__edgeSockets')) {" + init + "}")
    bundles = ("control-panel", "documents") if documents else ("control-panel",)
    ws = edge_workspace(enable=bundles, proxies=True, stub=services)
    original = ws._upstream_args

    def upstream_args(upstream):
        return [value + "/editor" if value == f"code={upstream}" else value for value in original(upstream)]

    monkeypatch.setattr(ws, "_upstream_args", upstream_args)
    return ws


@pytest.fixture
def configured_panel(edge_workspace, monkeypatch):
    """Seed only the harness's private bundle config and files before Workspace launches."""
    services = _Services()
    ws = _service_workspace(edge_workspace, monkeypatch, services)
    original = ws._upstream_args

    def settings(upstream):
        args = original(upstream)
        if importlib.util.find_spec("ruamel"):
            from pathlib import Path
            import ruamel.yaml

            # The child starts with a scrubbed environment. Retain the optional
            # round-trip editor when pytest was launched with dependency injection.
            package_root = Path(ruamel.yaml.__file__).resolve().parents[2]
            ws._env["PYTHONPATH"] += ":" + str(package_root)
        settings_file = ws.root / "bundle-settings.json"
        config = json.loads(settings_file.read_text())
        panel = config["control-panel"]

        def write(name, data):
            path = ws.state / name
            path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
            return path

        routes = """# Retain this comment when reordering reasoning candidates.
routes:
  reasoning:
  - upstream: antigravity/model-a
    provider: anthropic
    image: false
    efforts: {low: low, medium: medium, high: high, xhigh: xhigh, max: max}
  - upstream: aistudio/model-b
    provider: gemini
    image: true
    efforts: {low: 1024, medium: 4096, high: 8192, xhigh: 16384, max: 32768}
"""
        override = {"overrides": {"codex/reserve": {"channel": "codex", "upstream_model": "fixture-codex",
                       "accounts": {"plan_type": ["pro"]}, "headers": {}, "enabled": True}}}
        services.files = {key: write(key + (".yaml" if key == "routes_file" else ".json"), value)
                          for key, value in {
            "routes_file": routes,
            "context_overrides_file": {"overrides": {}},
            "compaction_file": {"proactive": {"enabled": False, "trigger_tokens": 800000}},
            "decision_policy_file": {"enabled": True, "priority_order": ["aistudio", "bifrost"]},
            "subagent_policy_file": {"version": 1, "enabled": True, "mode": "follow_main",
                                     "subagent_pool_routes": ["reasoning"], "route_by_main": {"reasoning": "reasoning"},
                                     "fallback_when_main_unknown": "reasoning", "tier_order": ["reasoning"]},
            "agy_safety_policy_file": {"enabled": False, "trip_threshold": 3, "log_path": str(ws.state / "sentinel.log")},
            "searxng_rag_policy_file": {"top_k": 8, "rerank": {"enabled": True}},
            "cpa_overrides_file": override,
        }.items()}
        cpa_digest = hashlib.sha256(services.files["cpa_overrides_file"].read_bytes()).hexdigest()
        services.files["cpa_overrides_status_file"] = write("cpa-render.json", {
            "declaration_sha256": cpa_digest,
            "overrides": {"codex/reserve": {"state": "active", "rendered": 1, "cpa_lists": True}},
        })
        panel["policies"] = {key: str(path) for key, path in services.files.items()}
        token_file = write("bifrost-credential", "isolated-fixture\n")
        token_file.chmod(0o600)
        panel["proxies"] = {"bifrost_setup_token": {"name": "isolated-bifrost", "source": "plain_file",
                            "location": str(token_file), "require_mode_0600": True}}
        # Both files belong to the disposable Edge test home; neither
        # fixture starts a real MCP subprocess or uses the user's Claude home.
        claude_home = ws.home / ".claude"
        registry = claude_home / ".claude.json"
        registry.write_text(json.dumps({"mcpServers": {
            "fixture-mcp": {"command": "/usr/bin/false"}, "offline-mcp": {"command": "/usr/bin/false"},
        }}))
        (claude_home / "settings.json").write_text(json.dumps({"model": "fixture-model"}))
        panel["claude"]["health_argv"] = ["/usr/bin/printf", "fixture-mcp: /usr/bin/false - ✔ Connected\\noffline-mcp: /usr/bin/false - ✘ Failed to connect\\n"]
        panel["hosts"]["ssh_bin"] = "/usr/bin/false"
        panel["vpn"] = {"docker_bin": "/usr/bin/false", "control_port": urlsplit(upstream).port}
        settings_file.write_text(json.dumps(config))
        return args

    monkeypatch.setattr(ws, "_upstream_args", settings)
    with ws:
        page = ws.open_page(path=None)
        _proxy_routes(ws, page)
        yield ws, page, services


def _proxy_routes(ws, page):
    # Production computes the service origins by offset. --port 0 intentionally
    # binds each listener independently; only the network destination is remapped.
    from mpworkspace.proxy import default_subport_specs

    port = urlsplit(ws.url).port
    for service, offset in ((spec.name, spec.port_offset) for spec in default_subport_specs()):
        front = f"http://127.0.0.1:{port + offset}"
        actual = ws.proxy_urls[f"proxy-{service}"]
        if front != actual:
            def relay(route, request, src=front, dst=actual, service_id=service):
                headers = request.all_headers()
                if request.is_navigation_request() and service_id == "cpa":
                    headers.setdefault("sec-fetch-site", "same-site")
                    headers.setdefault("sec-fetch-mode", "navigate")
                    headers.setdefault("sec-fetch-dest", "iframe")
                if headers.get("origin") == src:
                    headers["origin"] = dst
                    # Playwright APIRequestContext does not always include the
                    # browser-generated metadata on a replayed same-origin POST.
                    headers.setdefault("sec-fetch-site", "same-origin")
                from playwright.sync_api import Error

                try:
                    upstream = route.fetch(url=dst + request.url[len(src):], headers=headers,
                                           max_redirects=0, timeout=35000)
                    route.fulfill(response=upstream)
                except Error as exc:
                    # Long-polls can be pending when the harness closes the
                    # browser. No response is left to fulfill after teardown.
                    if not ws._closed or "disposed" not in str(exc):
                        raise

            page.context.route(front + "/**", relay)


def _tab(page, name):
    return page.locator(f'.cp-tabs [data-v="{name}"]')


def _open_panel(page):
    from playwright.sync_api import expect

    page.locator("#toggle-control-panel").click()
    expect(page.locator(".cp-overlay")).to_be_visible()


def _editor(page):
    return page.frame_locator(".cp-codeframe").locator('body[data-booted="yes"]')


def _pdf_open(page):
    from playwright.sync_api import expect

    page.locator('button[data-rel="editor-preview.pdf"]').click()
    pdf = page.locator('[data-role="preview-rendered"]')
    expect(pdf.locator('.pdfpage[src*="/api/pagesvg"]')).to_be_visible()
    expect(pdf.locator('.textLayer span').first).to_contain_text("Editor preview")
    for _ in range(3):
        page.locator('#preview-pane [data-action="preview-zoom-in"]').click()
    scroll = pdf.evaluate("el => { el.scrollTop = 123; return el.scrollTop; }")
    assert scroll > 0, "fixture must actually scroll"
    return pdf, scroll


def _pdf_state(page):
    return page.evaluate("""() => {
      const pdf = document.querySelector('[data-role="preview-rendered"]');
      return {top: pdf.scrollTop, vectors: pdf.querySelectorAll('.pdfpage[src*="/api/pagesvg"]').length,
              text: pdf.querySelectorAll('.textLayer span').length};
    }""")


def test_overlay_owns_pointer_above_workspace_panes(configured_panel):
    from playwright.sync_api import expect

    ws, page, _ = configured_panel
    page.goto(ws.url)
    _open_panel(page)
    _tab(page, "perf").click()
    summary = page.locator("#perf-ucp-body details > summary").filter(has_text="42 ms")
    expect(summary).to_be_visible()
    hit = summary.evaluate("""el => {
      const r = el.getBoundingClientRect();
      const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
      return {owns: !!hit?.closest('.cp-overlay'), hit: hit?.className};
    }""")
    assert hit["owns"], hit


def test_control_panel_overlay_and_desktop_escape_keep_pdf_hot(edge_workspace, monkeypatch):
    from playwright.sync_api import expect

    with _service_workspace(edge_workspace, monkeypatch, _Services(), documents=True) as ws:
        ws.write_document("editor-preview.pdf", "Editor preview")
        page = ws.open_page(path=None)
        _proxy_routes(ws, page)
        page.goto(ws.url)
        _pdf_open(page)
        _open_panel(page)
        overlay = page.locator(".cp-overlay")
        pop = page.locator("#svcpop")
        expect(pop).to_be_visible()
        assert overlay.evaluate("""el => {
          const s = getComputedStyle(el), r = el.getBoundingClientRect();
          return [s.position, s.zIndex, r.x, r.y, r.width, r.height];
        }""") == ["fixed", "50", 0, 0, 1440, 900]
        assert overlay.evaluate("""el => {
          el.style.setProperty('--vtop', '19px'); el.style.setProperty('--vvh', '613px');
          const r = el.getBoundingClientRect(), result = [r.top, r.height];
          el.style.removeProperty('--vtop'); el.style.removeProperty('--vvh'); return result;
        }""") == [19, 613]
        before = _pdf_state(page)
        assert before["vectors"] and before["text"]
        _tab(page, "code").click()
        editor = _editor(page)
        expect(editor).to_be_visible()
        assert editor.evaluate("el => el.ownerDocument.defaultView.editorDefaults") == {"editor.tabSize": 2}
        frame_src = page.locator(".cp-codeframe").get_attribute("src")
        assert frame_src and urlsplit(frame_src).port == urlsplit(ws.url).port + 6
        expect(page.locator(".cp-codebar")).to_be_hidden()
        assert _pdf_state(page) == before
        page.keyboard.press("Escape")
        expect(page.locator(".cp-code")).to_be_hidden()
        expect(overlay).to_be_visible()
        expect(page.locator(".cp-codeframe")).to_have_attribute("src", frame_src)
        assert _pdf_state(page) == before
        page.keyboard.press("Escape")
        expect(overlay).to_be_hidden()
        page.set_viewport_size({"width": 800, "height": 700})
        _open_panel(page)
        expect(page.locator("html")).to_have_class(re.compile(r"\bws-narrow\b"))
        expect(page.locator("html")).not_to_have_class(re.compile(r"\bws-popout-off\b"))
        expect(pop).to_be_visible()


def test_code_owner_false_reclaims_and_notifies_displaced_editor(edge_workspace, monkeypatch):
    from playwright.sync_api import expect

    with _service_workspace(edge_workspace, monkeypatch, _Services()) as ws:
        first = ws.open_page(path=None)
        second = ws.open_second_device(path=None)
        for page in (first, second):
            _proxy_routes(ws, page)
        # Simulate a sleeping tab by holding only its proxy watch requests. The
        # top-level /api/code/owner query still reaches the real owner store.
        frozen = []
        waiting = True
        front = urlsplit(ws.url).port + 6
        pattern = f"http://127.0.0.1:{front}/__ws/code/owner?*"

        def pause_watch(route):
            if waiting:
                frozen.append(route)
            else:
                route.fallback()

        first.context.route(pattern, pause_watch)
        for page in (first, second):
            page.goto(ws.url)
            _open_panel(page)
        _tab(first, "code").click()
        expect(_editor(first)).to_be_visible()
        first.keyboard.press("Escape")
        _tab(second, "code").click()
        expect(_editor(second)).to_be_visible()
        with first.expect_response(re.compile(r"/api/code/owner\?now=1&inst=.+")) as response:
            _tab(first, "code").click()
        assert response.value.json()["owner"] is False
        expect(_editor(first)).to_be_visible()
        expect(second.locator(".cp-codegone")).to_be_visible()
        expect(second.locator(".cp-codeframe[src]")).to_have_count(0)
        waiting = False
        for route in frozen:
            route.fallback()
        second.locator(".cp-codetake").click()
        expect(_editor(second)).to_be_visible()
        expect(first.locator(".cp-codegone")).to_be_visible()
        expect(first.locator(".cp-codeframe[src]")).to_have_count(0)


def test_desktop_code_popup_has_no_terminal_lease_and_pulls_back(edge_workspace, monkeypatch):
    from playwright.sync_api import expect

    with _service_workspace(edge_workspace, monkeypatch, _Services()) as ws:
        main = ws.open_page(path=None)
        _proxy_routes(ws, main)
        main.goto(ws.url)
        _edge_harness.expect_terminal_connected(main)
        _open_panel(main)
        tab = _tab(main, "code")
        tab.click()
        expect(_editor(main)).to_be_visible()
        pop = main.frame_locator(".cp-codeframe").locator(".titlebar-right .ws-code-p")
        expect(pop).to_be_visible()
        with main.expect_popup() as popup:
            pop.dispatch_event("pointerdown", {"button": 0, "pointerType": "mouse"})
        child = popup.value
        expect(child).to_have_url(re.compile(r"\?win=code(?:&|$)"))
        expect(_editor(child)).to_be_visible()
        expect(child.locator(".xterm")).to_have_count(0)
        assert not child.evaluate("__edgeSockets.some(s => ['/ws', '/ws/sys'].includes(new URL(s.url).pathname))")
        expect(tab).to_have_class(re.compile(r"\bwinout\b"))
        expect(main.locator(".cp-code")).to_be_hidden()
        tab.click()
        expect(_editor(main)).to_be_visible()
        expect(tab).not_to_have_class(re.compile(r"\bwinout\b"))
        _edge_harness.expect_terminal_connected(main)
        assert child.is_closed(), "pull-back must retire the detached editor"


def test_coarse_code_suspends_pdf_and_ignores_late_handover(edge_workspace, monkeypatch):
    from playwright.sync_api import expect

    with _service_workspace(edge_workspace, monkeypatch, _Services(), documents=True) as ws:
        ws.write_document("editor-preview.pdf", "Editor preview")
        # A coarse-pointer tablet keeps pop-outs in auto mode, independently of the editor's touch behavior.
        page = ws.open_mobile_page((844, 720), path=None)
        _proxy_routes(ws, page)
        page.goto(ws.url)
        assert page.evaluate("innerWidth === 844 && matchMedia('(pointer: coarse)').matches")
        pdf, scroll = _pdf_open(page)
        _open_panel(page)
        expect(page.locator("html")).not_to_have_class(re.compile(r"\bws-popout-off\b"))
        expect(page.locator("#svcpop")).to_be_visible()
        tab = _tab(page, "code")
        closes = page.locator(".cp-codebar .codex")
        # Capture at document bubbling, after the application event handler but
        # before timers, network responses, or the next animation frame can run.
        page.evaluate("""() => {
          window.clickPDF = [];
          document.addEventListener('click', event => {
            if (!event.target.closest('[data-v=code], .codex')) return;
            const pdf = document.querySelector('[data-role=preview-rendered]');
            window.clickPDF.push({top: pdf.scrollTop,
              vectors: pdf.querySelectorAll('.pdfpage[src*="/api/pagesvg"]').length,
              text: pdf.querySelectorAll('.textLayer span').length,
              hidden: document.querySelector('.cp-code').hidden});
          });
        }""")
        tab.tap()
        assert page.evaluate("clickPDF[0]") == {"top": scroll, "vectors": 0, "text": 0, "hidden": False}
        editor = _editor(page)
        expect(editor).to_be_visible()
        defaults = editor.evaluate("el => el.ownerDocument.defaultView.editorDefaults")
        assert {key: defaults.get(key) for key in (
            "editor.tabSize", "extensions.webWorker", "editor.minimap.enabled", "editor.stickyScroll.enabled",
            "workbench.editor.limit.value", "workbench.layoutControl.enabled",
        )} == {"editor.tabSize": 2, "extensions.webWorker": False, "editor.minimap.enabled": False,
               "editor.stickyScroll.enabled": False, "workbench.editor.limit.value": 3,
               "workbench.layoutControl.enabled": False}
        for button in closes.all():
            box = button.bounding_box()
            assert box["width"] >= 44 and box["height"] >= 44
        editor.evaluate("el => el.ownerDocument.defaultView.delayHandover = true")
        closes.first.tap()
        closed = page.evaluate("clickPDF[1]")
        assert closed["hidden"] and closed["top"] == scroll and closed["vectors"] > 0
        expect(pdf.locator(".textLayer span").first).to_be_visible(timeout=700)
        expect(page.locator(".cp-codeframe[src]")).to_have_count(0)

        tab.tap()
        expect(editor).to_be_visible()
        editor.evaluate("el => el.ownerDocument.defaultView.delayHandover = true")
        # Two synchronous user handlers, with the first handover still pending.
        page.evaluate("""() => {
          document.querySelector('.cp-codebar .codex').click();
          document.querySelector('.cp-tabs [data-v=code]').click();
        }""")
        expect(page.frame_locator(".cp-codeframe").locator('body[data-late-handover="sent"]')).to_be_visible()
        expect(editor).to_be_visible()
        assert _pdf_state(page) == {"top": scroll, "vectors": 0, "text": 0}


def test_models_state_context_cpa_and_reload(configured_panel):
    from playwright.sync_api import expect

    ws, page, services = configured_panel
    page.goto(ws.url)
    _open_panel(page)
    _tab(page, "models").press("Enter")
    route = page.locator('[data-route="reasoning"]')
    expect(route.locator("[data-model] .nm")).to_have_text(["fixture-a", "fixture-b"])
    expect(route.locator(".channel-blocked")).to_have_text(re.compile("锁定"))
    # A UCP cooldown is one mark: the status capsule (with countdown) in the row's top-right slot.
    ucp_chip = route.locator('[data-model="fixture-b"] .r1 .st.ucp-cool')
    expect(ucp_chip).to_have_text(re.compile(r"^UCP \d+:\d\d$"))
    expect(route.locator(".r2 .ucp-cool")).to_have_count(0)
    cpa_chip = route.locator('[data-model="fixture-a"] .r2 .cooldown-chip').filter(has_text="CPA")
    expect(cpa_chip).to_be_visible()
    for row_sel in ('[data-model="fixture-a"]', '[data-model="fixture-b"]'):
        off_box = route.locator(f"{row_sel} .r2 .btn-off").bounding_box()
        clr_box = route.locator(f"{row_sel} .r2 .btn-clr").bounding_box()
        r2_box = route.locator(f"{row_sel} .r2").bounding_box()
        assert off_box and clr_box and off_box["x"] + off_box["width"] <= clr_box["x"], (row_sel, off_box, clr_box)
        # Everything below the name fits one line: no row spends a third line on a chip.
        assert r2_box["height"] <= clr_box["height"] + 2, (row_sel, r2_box, clr_box)
    chip_box = cpa_chip.bounding_box()
    assert chip_box["x"] + chip_box["width"] <= route.locator(
        '[data-model="fixture-a"] .r2 .btn-off').bounding_box()["x"], chip_box
    expect(page.locator(".btn-channel-clear")).to_contain_text("antigravity")
    cpa = page.locator(".cpa-card")
    expect(cpa.locator(".cpa-override-status")).to_contain_text("CPA 已列出")

    row = route.locator('[data-model="fixture-a"]')
    row.locator(".cw").press("Enter")
    row.locator(".cw-num").fill("200000")
    with page.expect_response("**/api/ucp/context/override") as saved:
        row.locator(".cw-put").press("Enter")
    assert saved.value.ok, saved.value.text()
    assert json.loads(services.files["context_overrides_file"].read_text())["overrides"]["antigravity/model-a"]["input_budget"] == 200000

    with page.expect_response(lambda r: urlsplit(r.url).path == "/api/cpa/overrides" and r.request.method == "POST") as saved:
        cpa.locator(".cpa-toggle").press("Enter")
    assert saved.value.ok, saved.value.text()
    assert json.loads(services.files["cpa_overrides_file"].read_text())["overrides"]["codex/reserve"]["enabled"] is False
    expect(cpa.locator(".cpa-override-status")).to_contain_text("等待渲染")
    expect(cpa.locator(".cpa-override-status")).not_to_contain_text("CPA 已列出")

    count = services.hits["GET", "/__routes"]
    with page.expect_response("**/api/ucp/routes") as refreshed:
        page.locator(".cp-reload").click()
    assert refreshed.value.ok and services.hits["GET", "/__routes"] > count
    expect(route).to_be_visible()
    expect(page.locator(".cp-frame[src]")).to_have_count(0)

    # At 390px mobile width, passive cooldown chips stay compact on the left and Clear stays pinned flush right.
    # The card columns follow the box width on resize alone: no reload, no repaint.
    wide_x = {route.bounding_box()["x"], page.locator(".cpa-card").bounding_box()["x"]}
    assert len(wide_x) == 2, wide_x
    routes_before = services.hits["GET", "/__routes"]
    page.set_viewport_size({"width": 390, "height": 844})
    page.wait_for_function("""() => {
      const a = document.querySelector('[data-route="reasoning"]').getBoundingClientRect();
      const b = document.querySelector('.cpa-card').getBoundingClientRect();
      return Math.abs(a.x - b.x) < 1 && b.y > a.y;
    }""")
    assert services.hits["GET", "/__routes"] == routes_before
    assert route.bounding_box()["width"] >= 330
    clr_rights = []
    cpa_box = route.locator('[data-model="fixture-a"] .r2 .cooldown-chip.cpa-cool').bounding_box()
    assert cpa_box and 24 <= cpa_box["height"] <= 30, cpa_box
    capsule = route.locator('[data-model="fixture-b"] .r1 .st.ucp-cool').bounding_box()
    assert capsule and capsule["height"] <= 24, capsule
    for row_sel in ('[data-model="fixture-a"]', '[data-model="fixture-b"]'):
        off_box = route.locator(f"{row_sel} .r2 .btn-off").bounding_box()
        clr_box = route.locator(f"{row_sel} .r2 .btn-clr").bounding_box()
        assert off_box and clr_box, (row_sel, off_box, clr_box)
        assert clr_box["height"] >= 44 and off_box["height"] >= 44, (row_sel, off_box, clr_box)
        assert off_box["x"] + off_box["width"] <= clr_box["x"], (row_sel, off_box, clr_box)
        clr_rights.append(clr_box["x"] + clr_box["width"])
    assert cpa_box["x"] + cpa_box["width"] <= route.locator(
        '[data-model="fixture-a"] .r2 .btn-off').bounding_box()["x"], cpa_box
    assert abs(clr_rights[0] - clr_rights[1]) <= 1, clr_rights


_CARD_NAMES_JS = """() => [...document.querySelectorAll('.cp-pane.cp-models .rt-nm, .cp-pane.cp-policy .rt-nm')]
  .filter((n) => n.offsetParent !== null)
  .map((n) => {
    const hd = n.closest('.rt-hd');
    const btns = [...hd.querySelectorAll('button')].filter((b) => b.offsetParent !== null);
    return {text: n.textContent, title: n.title, clipped: n.scrollWidth > n.clientWidth + 1,
            top: n.getBoundingClientRect().top,
            btnTops: btns.map((b) => b.getBoundingClientRect().top),
            fits: hd.getBoundingClientRect().right <= hd.closest('.svc-rt').getBoundingClientRect().right + 1};
  })"""


def test_card_names_wrap_buttons_instead_of_clipping(configured_panel, monkeypatch):
    """A card header gives its name priority: buttons wrap to a second line before the name is clipped."""
    ws, page, services = configured_panel
    long_route = "subagent-high-reasoning-overflow-route"
    original = _Services.__call__

    def patched(self, request):
        if urlsplit(request.path).path == "/__routes":
            self.hits[request.command, request.path] += 1
            return _send(request, {
                "routes": {long_route: [{"model": "fixture-a", "order": 1, "provider": "anthropic",
                                         "channel": "antigravity"}]},
                "cooldowns": {}, "channel_breakers": {}, "context": {"candidates": {}},
                "compaction": {"available": True}})
        return original(self, request)

    monkeypatch.setattr(_Services, "__call__", patched)
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(ws.url)
    _open_panel(page)
    for tab in ("models", "policy"):
        _tab(page, tab).click()
        page.locator(f".cp-pane.cp-{'models' if tab == 'models' else 'policy'} .rt-nm").first.wait_for()
        names = page.evaluate(_CARD_NAMES_JS)
        assert names, tab
        for row in names:
            # The tooltip always starts with the full text, so even a clipped name stays readable.
            assert row["title"].split("\n")[0] == row["text"], (tab, row)
            assert row["fits"], (tab, row)
            if len(row["text"]) <= 40:
                assert not row["clipped"], (tab, row)
        if tab == "models":
            head = next(r for r in names if r["text"] == long_route)
            # The buttons moved below the name instead of squeezing it.
            assert head["btnTops"] and min(head["btnTops"]) > head["top"], head


def test_route_editor_keeps_draft_on_conflict(configured_panel):
    from playwright.sync_api import expect

    ws, page, services = configured_panel
    page.goto(ws.url)
    _open_panel(page)
    _tab(page, "models").press("Enter")
    route = page.locator('[data-route="reasoning"]')
    route.get_by_role("button", name="编辑", exact=True).press("Enter")
    expect(route).to_have_class(re.compile(r"\bediting-card\b"))
    route.locator(".r1e .eff").first.press("Enter")
    expect(route.locator(".svc-eff .eh-col")).to_have_text(["low", "medium", "high", "xhigh", "max"])
    route.locator(".eff-back").press("Enter")
    route.get_by_role("button", name="↓", exact=True).first.press("Enter")
    order = route.locator(".r1e .nm")
    expect(order).to_have_text(["aistudio/model-b", "antigravity/model-a"])
    routes_file = services.files["routes_file"]
    before = routes_file.read_bytes()
    save = route.get_by_role("button", name="保存", exact=True)
    # A deterministic 409 at the API boundary isolates the editor's failure state.
    page.route("**/api/ucp/routes/save", lambda route: route.fulfill(
        status=409, json={"error": "conflict", "detail": "Fixture revision changed"}), times=1)
    with page.expect_response("**/api/ucp/routes/save") as rejected:
        save.press("Enter")
    assert rejected.value.status == 409
    expect(route.locator("button.warn")).to_contain_text("Fixture revision changed")
    expect(order).to_have_text(["aistudio/model-b", "antigravity/model-a"])
    assert routes_file.read_bytes() == before


def test_route_editor_drag_keys_buttons_and_effort_dropdowns(configured_panel, monkeypatch):
    """Order changes by dragging the grip, by ↑/↓ on the focused grip, or by the ↑/↓ buttons; effort is a dropdown."""
    from playwright.sync_api import expect

    ws, page, services = configured_panel
    original = _Services.__call__

    def patched(self, request):
        if urlsplit(request.path).path == "/__catalog":
            self.hits[request.command, request.path] += 1
            rows = yaml.safe_load(self.files["routes_file"].read_text())["routes"]
            return _send(request, {
                "raw_routes": rows, "tiers": ["low", "medium", "high", "xhigh", "max"],
                "efforts": [{"id": "none", "budget": 0}, {"id": "low", "budget": 1024},
                            {"id": "medium", "budget": 8192}, {"id": "high", "budget": 24576},
                            {"id": "xhigh", "budget": 32768}, {"id": "max", "budget": 65536}],
                "models": [
                    {"id": "antigravity/model-a", "prefix": "antigravity", "provider": "anthropic", "image": False,
                     "caps": {"thinking": True, "levels": ["low", "medium", "high", "xhigh", "max"]}},
                    {"id": "aistudio/model-b", "prefix": "aistudio", "provider": "gemini", "image": True,
                     "caps": {"thinking": True, "levels": None, "min": 1024, "max": 32768}},
                ]})
        return original(self, request)

    monkeypatch.setattr(_Services, "__call__", patched)
    page.goto(ws.url)
    _open_panel(page)
    _tab(page, "models").press("Enter")
    route = page.locator('[data-route="reasoning"]')
    route.get_by_role("button", name="编辑", exact=True).press("Enter")
    order = route.locator(".r1e .nm")
    grips = route.locator(".r1e .grip")
    expect(order).to_have_text(["antigravity/model-a", "aistudio/model-b"])
    expect(grips).to_have_text(["1", "2"])

    # Mouse drag: grab the second grip and drop it above the first row.
    rows = route.locator(".r1e")
    g = grips.nth(1).bounding_box()
    top = rows.first.bounding_box()
    page.mouse.move(g["x"] + g["width"] / 2, g["y"] + g["height"] / 2)
    page.mouse.down()
    page.mouse.move(g["x"] + g["width"] / 2, top["y"] + 2, steps=10)
    expect(rows.nth(1)).to_have_class(re.compile(r"\bdragging\b"))
    page.mouse.up()
    expect(order).to_have_text(["aistudio/model-b", "antigravity/model-a"])
    expect(route.locator(".r1e.dragging")).to_have_count(0)

    # Keyboard: the focused grip moves its row and keeps the focus on the moved row.
    grips.first.focus()
    page.keyboard.press("ArrowDown")
    expect(order).to_have_text(["antigravity/model-a", "aistudio/model-b"])
    expect(grips.nth(1)).to_be_focused()

    # The ↑/↓ buttons are still there.
    route.get_by_role("button", name="↑", exact=True).nth(1).press("Enter")
    expect(order).to_have_text(["aistudio/model-b", "antigravity/model-a"])

    # Effort: a native dropdown per tier lists the model's own values.
    low_b = rows.first.locator("label.ec-in").filter(has_text="low").locator("select")
    expect(low_b).to_have_value("1024")
    assert low_b.locator("option").all_text_contents() == ["1024", "8192", "24576", "32768"]
    low_b.select_option("8192")
    expect(rows.first.locator("label.ec-in").filter(has_text="low").locator("select")).to_have_value("8192")
    max_a = rows.nth(1).locator("label.ec-in").filter(has_text="max").locator("select")
    assert "max" in max_a.locator("option").all_text_contents()

    posted = []

    def capture(r):
        posted.append(r.request.post_data_json)
        r.fulfill(status=409, json={"error": "conflict", "detail": "Fixture revision changed"})

    page.route("**/api/ucp/routes/save", capture, times=1)
    with page.expect_response("**/api/ucp/routes/save"):
        route.get_by_role("button", name="保存", exact=True).press("Enter")
    body = posted[0]
    assert [m["upstream"] for m in body["models"]] == ["aistudio/model-b", "antigravity/model-a"]
    assert "low: 8192" in body["models"][0]["efforts"]

    # Phone width: the grip is a real touch target and the editing row still fits its card.
    page.set_viewport_size({"width": 390, "height": 844})
    box = grips.first.bounding_box()
    assert box["width"] >= 36 and box["height"] >= 40, box
    fits = page.evaluate("""() => [...document.querySelectorAll('.cp-models .r1e .r1')]
      .every((r) => r.scrollWidth <= r.clientWidth + 1)""")
    assert fits


def test_route_editor_success_writes_yaml_and_observes_gateway_reload(configured_panel):
    from playwright.sync_api import expect

    if not importlib.util.find_spec("ruamel"):
        pytest.skip("real route save requires ruamel.yaml (Wave 10 acceptance dependency)")
    ws, page, services = configured_panel
    page.goto(ws.url)
    _open_panel(page)
    _tab(page, "models").press("Enter")
    route = page.locator('[data-route="reasoning"]')
    route.get_by_role("button", name="编辑", exact=True).press("Enter")
    route.get_by_role("button", name="↓", exact=True).first.press("Enter")
    routes_file = services.files["routes_file"]
    before, inode = routes_file.read_bytes(), routes_file.stat().st_ino
    with page.expect_response("**/api/ucp/routes/save") as saved:
        route.get_by_role("button", name="保存", exact=True).press("Enter")
    assert saved.value.ok, saved.value.text()
    assert routes_file.stat().st_ino == inode
    assert routes_file.read_bytes().splitlines()[0] == before.splitlines()[0]
    assert [entry["upstream"] for entry in yaml.safe_load(routes_file.read_text())["routes"]["reasoning"]] == [
        "aistudio/model-b", "antigravity/model-a",
    ]
    expect(route.locator(".rt-saved")).to_contain_text("UCP 已加载新版本")


def test_policy_omitted_decision_fields_are_not_invented(configured_panel):
    from playwright.sync_api import expect

    ws, page, _ = configured_panel
    # Match legacy svc_policy_honest_e2e.py: the server fills defaults via decision_policy.validate(),
    # so this E2E stubs GET /api/ucp/decision-policy with omitted fields to verify the UI never
    # invents hardcoded defaults or posts omitted fields back.
    omitted = {
        "ok": True,
        "sha256": "stub-omitted-sha",
        "live_status": None,
        "policy": {"enabled": True, "priority_order": ["aistudio"], "aistudio": {}, "offload_gate": {}, "native_block": {}},
    }
    posted: list[dict] = []

    def _intercept(route):
        if route.request.method == "GET":
            route.fulfill(status=200, content_type="application/json", body=json.dumps(omitted))
            return
        posted.append(route.request.post_data_json)
        route.fulfill(status=200, content_type="application/json", body=json.dumps({**omitted, "sha256": "stub-omitted-sha-2"}))

    page.route("**/api/ucp/decision-policy", _intercept)
    page.goto(ws.url)
    _open_panel(page)
    _tab(page, "policy").click()
    decision = page.locator(".policy-card").filter(has_text="Decision-1")
    model = decision.locator('input[placeholder="未设置"]')
    expect(model).to_have_value("")
    for input_ in decision.locator('input[type="number"]').all():
        expect(input_).to_have_value("")
    decision.locator('input[placeholder="aistudio, bifrost"]').fill("bifrost, aistudio")
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/decision-policy")) as saved:
        decision.get_by_role("button", name="保存并热生效").press("Enter")
    assert saved.value.ok and posted == [{"priority_order": ["bifrost", "aistudio"]}]


def test_policy_compaction_and_sentinel_save(configured_panel):
    from playwright.sync_api import expect

    ws, page, services = configured_panel
    page.goto(ws.url)
    _open_panel(page)
    _tab(page, "policy").press("Enter")
    decision = page.locator(".policy-card").filter(has_text="Decision-1")
    toggle = decision.locator("button[aria-pressed]")
    expect(toggle).to_have_attribute("aria-pressed", "true")
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/decision-policy")) as disabled:
        toggle.press("Enter")
    assert disabled.value.ok, disabled.value.text()
    expect(toggle).to_have_attribute("aria-pressed", "false")
    assert json.loads(services.files["decision_policy_file"].read_text())["enabled"] is False

    comp = page.locator(".comp-card")
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/compaction")) as saved:
        comp.get_by_role("button", name="提前触发:关").press("Enter")
    assert saved.value.ok, saved.value.text()
    expect(comp.get_by_role("button", name="提前触发:开")).to_be_visible()
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/compaction")) as saved:
        comp.get_by_role("button", name="900K", exact=True).press("Enter")
    assert saved.value.ok, saved.value.text()
    expect(comp.get_by_role("button", name="900K", exact=True)).to_have_class("cur")
    assert json.loads(services.files["compaction_file"].read_text())["proactive"] == {"enabled": True, "trigger_tokens": 900000}

    sentinel = page.locator(".agy-safety-policy-card")
    expect(sentinel.locator(".agy-breaker-pill")).to_contain_text("antigravity")
    sentinel.locator('input[name="trip_threshold"]').fill("7")
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/agy-safety-policy")) as saved:
        sentinel.get_by_role("button", name="保存并热生效").press("Enter")
    assert saved.value.ok, saved.value.text()
    assert saved.value.json()["live_matched"] is False
    assert json.loads(services.files["agy_safety_policy_file"].read_text())["trip_threshold"] == 7
    expect(sentinel.locator(".pol-sha")).to_have_class(re.compile(r"\bwarn\b"))
    expect(sentinel).to_contain_text("尚未热加载")


def test_claude_hook_toggle_and_mcp_health(configured_panel):
    from playwright.sync_api import expect

    ws, page, _ = configured_panel
    page.goto(ws.url)
    _open_panel(page)
    _tab(page, "claude").press("Enter")
    connected = page.locator(".cenv").filter(has_text=re.compile(r"\bfixture-mcp\b")).locator(".cdot")
    offline = page.locator(".cenv").filter(has_text="offline-mcp").locator(".cdot")
    expect(connected).to_have_class("cdot ok")
    expect(offline).to_have_class("cdot bad")
    expect(connected).to_have_attribute("title", re.compile("Connected"))
    expect(offline).to_have_attribute("title", re.compile("Failed to connect"))
    hook = page.locator(".chook .csw").first
    expect(hook).to_be_enabled()
    path = ws.home / ".claude/settings.json"
    with page.expect_response("**/api/claude/settings/save") as saved:
        hook.press("Enter")
    assert saved.value.ok, saved.value.text()
    assert saved.value.request.post_data_json["hook"]["on"] is True
    disk = json.loads(path.read_text())
    assert disk["model"] == "fixture-model" and disk["hooks"]
    expect(page.locator(".chook .csw.on")).to_have_count(1)
    page.locator(".chook .csw.on").press("Enter")
    confirmation = page.locator(".svc-ask").get_by_role("button", name="确定", exact=True)
    expect(confirmation).to_be_visible()
    assert json.loads(path.read_text()) == disk
    with page.expect_response("**/api/claude/settings/save") as saved:
        confirmation.press("Enter")
    assert saved.value.ok and saved.value.request.post_data_json["hook"]["on"] is False
    expect(page.locator(".chook .csw.on")).to_have_count(0)
    assert not json.loads(path.read_text()).get("hooks")


def test_hosts_vpn_colab_chart_readable_on_dark_surface(configured_panel):
    from playwright.sync_api import expect

    ws, page, _ = configured_panel
    # External hosts/cloud integrations stop here. The browser requests the
    # production URLs; only those four responses come from the loopback stub.
    page.context.route(re.compile(re.escape(ws.url) + r"/api/(?:hosts(?:/stats)?|vpnbox/status|colab/status)(?:\?.*)?$"),
                       lambda route: route.fulfill(response=route.fetch(
                           url=ws.stub_url + route.request.url[len(ws.url):], timeout=3000)))
    page.goto(ws.url)
    _open_panel(page)
    _tab(page, "hosts").click()
    hosts = page.locator(".cp-hosts")
    expect(hosts.locator(".hcard").filter(has_text="Fixture host")).to_be_visible()
    expect(hosts.locator("[data-vpn]")).to_contain_text("fixture-tunnel")
    colab = hosts.locator("[data-colab]")
    expect(colab).to_contain_text("fixture-runtime")
    expect(colab).to_contain_text("29.50 CCU")
    spark = hosts.locator(".hspark polyline").first
    expect(spark).to_have_attribute("points", re.compile(r"\S+ \S+"), timeout=12000)
    trend = colab.locator("svg.cchart")
    trace = trend.locator("path").nth(2)
    expect(trace).to_have_attribute("d", re.compile(r"^M.+ L.+ L"))
    assert trace.evaluate("""el => {
      const rgb = (css) => {
        const pixel = document.createElement('canvas').getContext('2d', {willReadFrequently:true});
        pixel.fillStyle = css; pixel.fillRect(0, 0, 1, 1);
        return pixel.getImageData(0, 0, 1, 1).data;
      };
      const luma = ([r, g, b]) => [r,g,b].map(c => c/255)
        .map(c => c <= .04045 ? c/12.92 : ((c+.055)/1.055)**2.4)
        .reduce((sum,c,i) => sum + c*[.2126,.7152,.0722][i], 0);
      const card = luma(rgb(getComputedStyle(el.closest('.hcard')).backgroundColor));
      const line = luma(rgb(getComputedStyle(el).stroke));
      return card < .12 && (line + .05)/(card + .05) >= 3;
    }""")
    trend.dispatch_event("mousemove", {"clientX": trend.bounding_box()["x"] + 20})
    expect(trend.locator("circle")).to_have_attribute("visibility", "visible")
    with page.expect_response("**/api/colab/status?range=7d") as updated:
        colab.get_by_role("button", name="7d", exact=True).press("Enter")
    assert updated.value.ok
    expect(colab.get_by_role("button", name="7d", exact=True)).to_have_class("on")


def test_perf_filter_drilldown_and_bifrost_pin_end_time(configured_panel):
    from playwright.sync_api import expect

    ws, page, services = configured_panel
    page.goto(ws.url)
    _open_panel(page)
    _tab(page, "perf").press("Enter")
    ucp = page.locator("#perf-ucp-body")
    ucp.locator('input[name="route"]').fill("reasoning")
    with page.expect_response(lambda r: "route=reasoning" in r.url and "/api/ucp/perf?" in r.url) as filtered:
        ucp.locator('button[type="submit"]').press("Enter")
    assert filtered.value.ok and parse_qs(urlsplit(filtered.value.url).query)["route"] == ["reasoning"]
    row = ucp.locator(".perf-results > section details > summary").filter(has_text="42").last
    row.press("Enter")
    with page.expect_response(lambda r: "/api/ucp/perf?" in r.url and "request_id=fixture-request" in r.url) as drill:
        ucp.get_by_role("button", name="查看实际尝试").press("Enter")
    args = parse_qs(urlsplit(drill.value.url).query)
    assert drill.value.ok and args["kind"] == ["attempt"] and "route" not in args
    expect(ucp.locator(".perf-results")).to_contain_text("fallback-candidate")
    ucp.get_by_role("button", name="返回上次查询").press("Enter")
    expect(ucp.locator('input[name="route"]')).to_have_value("reasoning")

    with page.expect_response("**/api/ucp/perf/bifrost?*") as initial:
        page.locator('[data-perf-view="bifrost"]').press("Enter")
    assert initial.value.ok, initial.value.text()
    until = initial.value.json()["until"]
    bifrost = page.locator("#perf-bifrost-body")
    expect(bifrost.locator(".perf-results")).to_contain_text("12.5")
    with page.expect_response("**/api/ucp/perf/bifrost?*") as pinned:
        bifrost.get_by_role("button", name="固定本次结束时间").press("Enter")
    assert parse_qs(urlsplit(pinned.value.url).query)["end_time"] == [until]
    expect(bifrost.locator('input[name="end_time"]')).to_have_value(until)
    before = sum(n for (method, path), n in services.hits.items() if method == "GET" and path.startswith("/api/logs/dashboard?"))
    bifrost.locator('select[name="provider"]').select_option("cpa")
    with page.expect_response("**/api/ucp/perf/bifrost?*") as refreshed:
        bifrost.locator('button[type="submit"]').press("Enter")
    assert refreshed.value.json()["until"] == until
    assert refreshed.value.json()["provider"] == "cpa"
    assert sum(n for (method, path), n in services.hits.items() if method == "GET" and path.startswith("/api/logs/dashboard?")) == before + 1


def test_bifrost_refresh_hook_is_injected_on_any_build_and_reports_to_the_panel(configured_panel):
    """The proxy injects the hook into an arbitrary Bifrost page; it refetches 1h pages, skips fixed windows, reports."""
    from playwright.sync_api import expect

    ws, page, services = configured_panel
    page.clock.install()
    page.goto(ws.url)
    _open_panel(page)
    _tab(page, "bifrost").press("Enter")
    frame = page.frame_locator(".cp-frame")
    body = frame.locator("body")
    expect(frame.get_by_role("heading", name="Isolated service")).to_be_visible()

    def open_fixture(query):
        # Wait for this page's own marker: the previous page's chart would satisfy a chart check.
        body.evaluate("(el, q) => el.ownerDocument.defaultView.location.assign("
                      "'/workspace/dashboard?refresh-fixture=1' + q)", query)
        expect(frame.locator(f'body[data-fixture="refresh-fixture=1{query}"]')).to_be_attached()

    open_fixture("")
    chart = frame.locator("svg path")
    expect(chart).to_have_attribute("d", "M0 0 L20 7")
    assert frame.locator("#ws-dashboard-refresh").count() == 1
    reload = page.locator(".cp-reload")
    expect(reload).to_have_attribute("title", re.compile("每 30 秒自动刷新"))
    expect(reload).not_to_have_class(re.compile(r"\bwarn\b"))
    relative = "/api/logs/histogram?period=1h&provider=fixture"
    assert services.hits["GET", relative] == 1
    origin = body.evaluate("el => el.ownerDocument.defaultView.performance.timeOrigin")
    page.clock.fast_forward(30_000)
    expect(chart).to_have_attribute("d", "M0 0 L20 14")
    assert services.hits["GET", relative] == 2
    assert body.evaluate("el => el.ownerDocument.defaultView.performance.timeOrigin") == origin, "no page reload"
    assert body.evaluate("el => el.ownerDocument.defaultView.__actions") == [
        {"type": "api/invalidateTags", "payload": [{"type": "Logs"}]}]

    # An absolute window is left alone.
    open_fixture("&fixed=1")
    fixed = "/api/logs/histogram?start_time=1000&end_time=4600&provider=fixture"
    page.clock.run_for(65_000)
    assert services.hits["GET", fixed] == 1
    assert body.evaluate("el => el.ownerDocument.defaultView.__actions") == []

    # A page whose store cannot be found says so, and the panel shows it.
    open_fixture("&nostore=1")
    page.clock.run_for(16_000)
    expect(reload).to_have_class(re.compile(r"\bwarn\b"))
    expect(reload).to_have_attribute("title", re.compile("自动刷新未生效"))


@pytest.mark.parametrize("tab, target", [("bifrost", "/workspace/dashboard"), ("cpa", "/management.html#/usage")])
def test_embedded_service_refresh(configured_panel, tab, target):
    from playwright.sync_api import expect

    ws, page, services = configured_panel
    page.goto(ws.url)
    _open_panel(page)
    _tab(page, tab).click()
    frame = page.frame_locator(".cp-frame").locator("body")
    expect(frame.get_by_role("heading", name="Isolated service")).to_be_visible()
    # Every build carries the reload bridge, so the in-frame route survives a reload.
    assert frame.evaluate("el => !!el.ownerDocument.querySelector('#ws-svc-reload')")
    frame.evaluate("(el, path) => el.ownerDocument.defaultView.history.pushState({}, '', path)", target)
    previous = frame.evaluate("el => el.ownerDocument.defaultView.performance.timeOrigin")
    path = target.split("#")[0]
    before = services.hits["GET", path]
    with page.expect_response(lambda r: r.request.is_navigation_request()
                              and urlsplit(r.url).path == path) as result:
        page.locator(".cp-reload").click()
    assert result.value.ok and services.hits["GET", path] == before + 1
    frame.wait_for()
    assert frame.evaluate("el => el.ownerDocument.defaultView.location.href").endswith(target)
    assert frame.evaluate("el => el.ownerDocument.defaultView.performance.timeOrigin") > previous


def test_coarse_code_popout_opens_raw_noopener_tab(edge_workspace, monkeypatch):
    from playwright.sync_api import expect

    with _service_workspace(edge_workspace, monkeypatch, _Services()) as ws:
        page = ws.open_mobile_page((390, 790), path=None)
        _proxy_routes(ws, page)
        page.goto(ws.url)
        _open_panel(page)
        _tab(page, "code").tap()
        expect(_editor(page)).to_be_visible()
        pop = page.locator(".cp-codebar .cp-codepop")
        expect(pop).to_have_attribute("target", "_blank")
        expect(pop).to_have_attribute("rel", re.compile(r"\bnoopener\b"))
        href = pop.get_attribute("href")
        with page.context.expect_page() as opened:
            pop.tap()
        child = opened.value
        expect(child).to_have_url(href)
        expect(child.locator('body[data-booted="yes"]')).to_be_visible()
        assert child.evaluate("window.opener === null")
        assert "win" not in parse_qs(urlsplit(child.url).query)
        expect(page.locator(".cp-code")).to_be_hidden()
        expect(page.locator(".cp-codeframe[src]")).to_have_count(0)