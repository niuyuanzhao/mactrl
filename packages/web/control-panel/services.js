// Service tabs that embed the real web UIs (Bifrost, CPA management, AI Studio, Gemini Web) through the
// workspace's authenticated sub-port proxies. The iframe is created on the first visit of such a
// tab; at most one UI is loaded at a time and leaving the tab unloads it (Bifrost keeps a live
// WebSocket). Addresses are computed from the page location at runtime, never a loopback literal.
//
// Reload keeps the in-frame address: the proxy-injected script reloads itself on 'ws-svc-reload'
// and acknowledges with 'ws-svc-reloading'; without an acknowledgement (dead upstream page) a fresh
// iframe opens the last address the page reported via {ws:'svc-href'}.
//
// Bifrost pages also carry the proxy's dashboard auto-refresh hook, which reports
// {ws:'svc-refresh', state:'ready'|'unsupported'}; the state lives only as long as that page.
import { WaiterRegistry } from '../shared/events.js';
import { SERVICE_PROXY_OFFSETS, proxyBase } from './panel.js';

const RELOAD_ACK_MS = 350;
const REFRESH_STATES = Object.freeze(['ready', 'unsupported']);

export const SERVICE_STRINGS = Object.freeze({
  frameTitle: (label) => `${label} WebUI`,
  reopenedHome: '没有记录到这一页的地址，已重新打开首页',
});

/** Embedded service tabs in tab order; the CPA page is a single file loaded with a per-session nonce. */
export const SERVICE_TABS = Object.freeze([
  Object.freeze({ id: 'bifrost', label: 'Bifrost', offset: SERVICE_PROXY_OFFSETS.bifrost, path: '' }),
  Object.freeze({ id: 'cpa', label: 'CPAMC', offset: SERVICE_PROXY_OFFSETS.cpa, path: 'management.html', nonce: true }),
  Object.freeze({ id: 'a2a', label: 'AI Studio', offset: SERVICE_PROXY_OFFSETS.a2a, path: '' }),
  Object.freeze({ id: 'gw', label: 'Gemini Web', offset: SERVICE_PROXY_OFFSETS.gw, path: '' }),
]);

export function createServiceFrames(kit, { host, onRefreshState = null }) {
  const { win } = kit;
  // A fresh URL per session: the upstream sends no Cache-Control, so a heuristic-fresh cached copy
  // would skip the proxy's injected auto-login script.
  const nonce = String(Date.now());
  const tabs = new Map(SERVICE_TABS.map((t) => [t.id, t]));
  // A target of the Gemini Web tab, not a separately selectable tab.
  tabs.set('gwlogin', { label: 'Gemini Web login helper', offset: SERVICE_PROXY_OFFSETS.gwlogin, path: '' });
  const frameHref = Object.create(null);
  const refresh = Object.create(null);
  const reloadWaiters = new WaiterRegistry({ timers: { setTimeout: kit.later, clearTimeout: kit.cancel } });
  let frame = null;
  let frameView = null;
  let current = null;

  function src(id) {
    const t = tabs.get(id);
    const base = proxyBase(win?.location, t.offset);
    return t.nonce ? `${base}${t.path}?_=${nonce}` : `${base}${t.path}`;
  }

  const frameOrigin = (id) => new URL(src(id)).origin;

  function makeFrame(id) {
    const fr = kit.el('iframe', 'cp-frame');
    fr.setAttribute('title', SERVICE_STRINGS.frameTitle(tabs.get(id).label));
    return fr;
  }

  function cancelReload() {
    reloadWaiters.clear();
  }

  // A new page load (or none) forgets what the previous page reported.
  function setRefresh(id, state) {
    if ((refresh[id] ?? null) === state) return;
    if (state) refresh[id] = state;
    else delete refresh[id];
    if (typeof onRefreshState === 'function') onRefreshState(id, state);
  }

  function show(id) {
    if (!tabs.has(id)) return false;
    current = id;
    if (!frame) {
      frame = makeFrame(id);
      host.appendChild(frame);
    }
    frame.hidden = false;
    // The same tab again keeps its deep link and filters; only a different tab changes the address.
    if (frameView === id && frame.getAttribute('src')) return true;
    cancelReload();
    if (frameView) setRefresh(frameView, null);
    frameView = id;
    frame.setAttribute('title', SERVICE_STRINGS.frameTitle(tabs.get(id).label));
    frame.setAttribute('src', src(id));
    setRefresh(id, null);
    return true;
  }

  function hide() {
    cancelReload();
    if (current) setRefresh(current, null);
    current = null;
    if (!frame) return;
    frame.hidden = true;
    frame.removeAttribute('src');
  }

  function reload() {
    const id = current;
    if (!id || !frame || frame.hidden || !frame.contentWindow) return;
    reloadWaiters.clear();
    const targetWindow = frame.contentWindow, targetOrigin = frameOrigin(id);
    void reloadWaiters.sendAndWait((msg) => msg === 'ws-svc-reloading', () => {
      try { targetWindow.postMessage('ws-svc-reload', targetOrigin); } catch { /* Unreachable: timeout reopens. */ }
    }, {
      timeoutMs: RELOAD_ACK_MS,
      onTimeout() {
        if (current !== id || !frame || frame.hidden) return;
        const back = frameHref[id], fresh = makeFrame(id);
        fresh.setAttribute('src', back ? frameOrigin(id) + back : src(id));
        frame.replaceWith(fresh); frame = fresh; setRefresh(id, null);
        if (!back) kit.notify(SERVICE_STRINGS.reopenedHome);
      },
    });
  }

  function onMessage(e) {
    const id = current;
    if (!id || !frame || frame.hidden || e.source !== frame.contentWindow) return;
    if (e.origin !== frameOrigin(id)) return;
    if (e.data === 'ws-svc-reloading') {
      reloadWaiters.resolve(e.data);
    } else if (e.data && e.data.ws === 'svc-href' && typeof e.data.href === 'string'
      && e.data.href.charAt(0) === '/' && e.data.href.charAt(1) !== '/') {
      frameHref[id] = e.data.href;
    } else if (e.data && e.data.ws === 'svc-refresh' && REFRESH_STATES.includes(e.data.state)) {
      setRefresh(id, e.data.state);
    }
  }

  win?.addEventListener?.('message', onMessage);

  return {
    show,
    hide,
    reload,
    src,
    refreshState: (id) => refresh[id] ?? null,
    get frame() { return frame; },
    dispose() {
      hide();
      win?.removeEventListener?.('message', onMessage);
      frame?.remove?.();
      frame = null;
    },
  };
}
