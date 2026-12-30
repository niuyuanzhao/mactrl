// Page lifecycle helpers: stale-asset detection, unclean-exit reporting, shared banners/toasts,
// capability/vendor asset loading, detached code host wiring, and phased cleanup bag.
// Strictly free of feature-module static imports so detached entries stay lightweight.

import { formatWsUrl, observeSnapshot } from '../shared/events.js';
import { NARROW_MEDIA_QUERY } from '../shared/layout-prefs.js';
import { attachEdgeSwipeGuard, attachHorizontalBarWheel, attachQuickTooltips } from '../shared/pointer-ui.js';
import { createSvgIcon } from '../shared/render.js';

const VERSION_POLL_MS = 60000, FOCUS_THROTTLE_MS = 2000, HEARTBEAT_MS = 5000, STALE_PEER_MS = 12000;
const STRINGS = Object.freeze({
  updateBar: '有新版本 · 刷新页面',
  updateTitle: '将重新加载页面（终端需重新连接一次，tmux 会话不受影响）',
});

export const BUNDLE_ALIAS_MAP = Object.freeze(Object.assign(Object.create(null), {
  translate: 'translate', translation: 'translate', documents: 'translate',
  explainer: 'explainer', 'control-panel': 'control-panel', control_panel: 'control-panel', admin: 'control-panel',
  voice: 'voice',
}));

export const OPTIONAL_MODULE_SPECIFIERS = Object.freeze(Object.assign(Object.create(null), {
  translate: '../translate/pipeline.js', explainer: '../explainer/panel.js',
  'control-panel': '../control-panel/panel.js', voice: '../voice/session.js',
}));

export const OPTIONAL_VIEW_SPECIFIERS = Object.freeze(Object.assign(Object.create(null), {
  translate: '../views/translate-view.js', explainer: '../views/explainer-view.js',
  'control-panel': '../views/control-panel-view.js', voice: '../views/voice-view.js',
}));

export const VENDOR_ASSET_PROFILES = Object.freeze({
  terminal: Object.freeze({
    styles: Object.freeze(['/static/vendor/dist/xterm.css', '/static/vendor/dist/terminal-fonts.css']),
    scripts: Object.freeze([
      ['/static/vendor/dist/xterm.js', 'Terminal'], ['/static/vendor/dist/addon-fit.js', 'FitAddon.FitAddon'],
      ['/static/vendor/dist/addon-unicode11.js', 'Unicode11Addon.Unicode11Addon'],
      ['/static/vendor/dist/addon-web-links.js', 'WebLinksAddon.WebLinksAddon'],
      ['/static/vendor/dist/addon-webgl.js', 'WebglAddon.WebglAddon'],
    ]),
  }),
  document: Object.freeze({
    styles: Object.freeze(['/static/vendor/dist/katex.min.css', '/static/vendor/dist/pdf_viewer.css']),
    scripts: Object.freeze([
      ['/static/vendor/dist/markdown-it.min.js', 'markdownit'], ['/static/vendor/dist/katex.min.js', 'katex'],
      ['/static/vendor/dist/mathsplit.min.js', 'MathSplit'],
    ]),
  }),
  explainer: Object.freeze({
    styles: Object.freeze(['/static/vendor/dist/katex.min.css']),
    scripts: Object.freeze([
      ['/static/vendor/dist/markdown-it.min.js', 'markdownit'], ['/static/vendor/dist/katex.min.js', 'katex'],
      ['/static/vendor/dist/mathsplit.min.js', 'MathSplit'],
    ]),
  }),
});

export const EX_POP_PATHS = Object.freeze(['M5.5 5.5V3.2A1.2 1.2 0 0 1 6.7 2h6.1A1.2 1.2 0 0 1 14 3.2v6.1a1.2 1.2 0 0 1-1.2 1.2h-2.3']);
export const EX_DOCK_PATHS = Object.freeze(['M9.5 2H3.5A1.5 1.5 0 0 0 2 3.5v9A1.5 1.5 0 0 0 3.5 14H12a1.5 1.5 0 0 0 1.5-1.5V8M14 2L7.5 8.5M7.5 4.5v4h4']);

/** Resolve canonical optional bundle specs from a server capabilities payload. */
export function resolveOptionalModules(capabilities) {
  if (!capabilities || typeof capabilities !== 'object') return [];
  const rawNames = [];
  if (Array.isArray(capabilities.bundles)) for (const e of capabilities.bundles) if (typeof e === 'string') rawNames.push(e);
  if (capabilities.modules && typeof capabilities.modules === 'object' && !Array.isArray(capabilities.modules)) {
    for (const [k, on] of Object.entries(capabilities.modules)) if (on === true) rawNames.push(k);
  }
  const out = [], seen = new Set();
  for (const raw of rawNames) {
    const key = raw.trim().toLowerCase();
    const canonical = Object.hasOwn(BUNDLE_ALIAS_MAP, key) ? BUNDLE_ALIAS_MAP[key] : null;
    if (!canonical || seen.has(canonical)) continue;
    seen.add(canonical);
    out.push(Object.freeze({ name: canonical, specifier: OPTIONAL_MODULE_SPECIFIERS[canonical] }));
  }
  return out;
}

/** Return true when `canonicalName` is enabled in `capabilities`. */
export function hasCapabilityBundle(capabilities, canonicalName) {
  return resolveOptionalModules(capabilities).some((s) => s.name === canonicalName);
}

/** Resolve capabilities preferring explicit injection, SSR window.__CAPABILITIES__, then API. */
export async function resolveSurfaceCapabilities({ capabilities, window: win, api }) {
  const inline = capabilities ?? (win?.__CAPABILITIES__ && typeof win.__CAPABILITIES__ === 'object' ? win.__CAPABILITIES__ : null);
  if (inline) return inline;
  const res = await api.getJson('/api/capabilities', { cache: 'no-store' });
  return res.ok && res.data && typeof res.data === 'object' ? res.data : { bundles: [] };
}

/** Format a same-origin WebSocket URL for `path`, falling back to `path` in headless harnesses. */
export function resolveWsUrl(win, path) {
  if (!win?.location?.host) return path;
  try { return formatWsUrl(path, win.location); } catch { return path; }
}

/** Inject deduped vendor stylesheets and load pinned classic scripts for a named asset profile. */
export async function loadVendorAssets(profileName, { document: doc, window: win, loadScript, resolveUrl }) {
  const profile = VENDOR_ASSET_PROFILES[profileName];
  if (!profile) throw new RangeError(`Unknown vendor asset profile: ${profileName}`);
  if (!doc?.head || typeof doc.createElement !== 'function' || typeof doc.head.appendChild !== 'function'
      || !win?.location?.protocol?.startsWith?.('http')) return;
  const resolve = typeof resolveUrl === 'function' ? resolveUrl : (h) => h;
  for (const raw of profile.styles) {
    if (doc.querySelector?.(`link[rel="stylesheet"][href="${raw}"], link[rel="stylesheet"][href^="${raw}?"]`)) continue;
    try {
      const link = doc.createElement('link'), resolved = resolve(raw, win);
      link.rel = 'stylesheet'; link.href = resolved;
      link.setAttribute?.('rel', 'stylesheet'); link.setAttribute?.('href', resolved);
      link.onerror = () => {};
      doc.head.appendChild(link);
    } catch {}
  }
  if (typeof loadScript === 'function') {
    await Promise.allSettled(profile.scripts.map(([u, g]) => loadScript(resolve(u, win), { document: doc, globalName: g })));
  }
}

/** Append declarative command buttons into `host`, skipping existing IDs to stay bind-once. */
export function bindCommandButtons(host, doc, listen, specs) {
  if (!host?.appendChild || !doc?.createElement) return [];
  const created = [];
  for (const s of specs) {
    if (!s || s.when === false || (s.id && doc.getElementById?.(s.id))) continue;
    const btn = doc.createElement('button');
    btn.setAttribute('type', 'button');
    if (s.id) btn.setAttribute('id', s.id);
    btn.className = s.className ?? 'ws-btn ctl-sm ws-icon-btn';
    if (s.title) btn.setAttribute('title', s.title);
    if (s.ariaLabel) btn.setAttribute('aria-label', s.ariaLabel);
    if (s.hidden !== undefined) btn.hidden = Boolean(s.hidden);
    if (s.icon) btn.appendChild(createSvgIcon(doc, s.icon.paths, { rect: s.icon.rect }));
    else if (s.text) btn.textContent = s.text;
    if (typeof s.onClick === 'function') listen(btn, 'click', s.onClick);
    if (s.before?.parentNode === host && host.insertBefore) host.insertBefore(btn, s.before);
    else host.appendChild(btn);
    created.push(btn);
  }
  return created;
}

/** Bind source/origin-gated code-server iframe messages, close buttons, and Escape retirement. */
export function bindDetachedCodeHost({ window: win, document: doc, listen, getCode, isRetired, onRetire }) {
  listen(win, 'message', (e) => {
    const f = getCode()?.frame;
    if (!f?.src || e.source !== f.contentWindow || e.origin !== new URL(f.src).origin) return;
    if (e.data?.ws === 'code-ready') f.contentWindow.postMessage({ ws: 'code-host', win: true, bar: false }, e.origin);
    else if (e.data === 'ws-code-close') void onRetire();
  });
  listen(getCode()?.root, 'click', (e) => {
    if (!e.target?.closest?.('.codex, .cp-codegone button:last-child')) return;
    e.stopPropagation(); void onRetire();
  }, true);
  listen(doc, 'keydown', (e) => {
    if (e.key !== 'Escape' || isRetired()) return;
    e.stopImmediatePropagation(); void onRetire();
  }, true);
}

/** Extract the asset version string from a /api/version JSON payload. */
export function readAssetVersion(data) {
  if (!data || typeof data !== 'object') return null;
  const v = data.v ?? data.version;
  return typeof v === 'string' && v ? v : null;
}

function reloadCurrentLocation() { globalThis.location?.reload?.(); }

/** Poll /api/version with single-flight observation; prompt when busy, reload quietly when idle. */
export function createUpdateChecker({
  api, document: doc, bootVersion: init = null, isBusy = () => true, onStale,
  reload = reloadCurrentLocation, setRepeat = (fn, ms) => setInterval(fn, ms),
  clearRepeat = (id) => clearInterval(id), now = () => Date.now(),
} = {}) {
  let bootVersion = typeof init === 'string' && init ? init : null;
  let timer = null, focusAt = -Infinity, stale = false, disposed = false, outcome = 'current';

  const observer = observeSnapshot({
    want: () => !disposed && doc?.visibilityState !== 'hidden',
    read: ({ signal }) => api.getJson('/api/version', { cache: 'no-store', signal }),
    accept(res) {
      if (!res?.ok) { outcome = 'error'; return; }
      const served = readAssetVersion(res.data);
      if (!served) { outcome = 'unknown'; return; }
      if (bootVersion === null) { bootVersion = served; outcome = 'boot'; return; }
      if (served === bootVersion) { outcome = 'current'; return; }
      if (isBusy()) { if (!stale) { stale = true; onStale?.(); } outcome = 'prompt'; return; }
      if (doc?.visibilityState !== 'hidden') reload();
      outcome = 'reload';
    },
    onError: () => { outcome = 'error'; },
  });

  async function check() {
    if (disposed || doc?.visibilityState === 'hidden') return 'hidden';
    await observer.wake({ join: true });
    return disposed || doc?.visibilityState === 'hidden' ? 'hidden' : outcome;
  }

  return {
    check,
    start() { if (timer === null) timer = setRepeat(() => { void check(); }, VERSION_POLL_MS); return check(); },
    onFocus() { const t = now(); if (t - focusAt < FOCUS_THROTTLE_MS) return null; focusAt = t; return check(); },
    stop() { disposed = true; if (timer !== null) clearRepeat(timer); timer = null; observer.dispose(); },
  };
}

/** Build the clickable update banner (DOM + textContent only). */
export function showUpdateBar({ document: doc, reload = reloadCurrentLocation } = {}) {
  if (!doc?.body) return null;
  const existing = doc.getElementById?.('ws-update-bar');
  if (existing) return existing;
  const bar = doc.createElement('button');
  bar.setAttribute('type', 'button'); bar.setAttribute('id', 'ws-update-bar');
  bar.className = 'ws-banner'; bar.textContent = STRINGS.updateBar; bar.setAttribute('title', STRINGS.updateTitle);
  bar.addEventListener('click', reload);
  doc.body.appendChild(bar);
  return bar;
}

/** Count the mounted preview/translation DOM and record its current display mode. */
export function snapshotExitLayout({ document: doc, window: win, preview, translate, file = '', pane = 'wide' } = {}) {
  const pdf = preview?.pdfView, artifact = preview?.activeDocument, tr = translate?.isOn?.() && translate.showMode?.();
  const view = !file ? '' : tr === 'both' ? 'both' : tr === 'zh' ? 'tp'
    : pdf || artifact?.kind === 'pdf' ? 'pdf' : artifact?.markdown && preview?.previewMode !== 'source' ? 'md' : 'orig';
  const heap = win?.performance?.memory?.usedJSHeapSize;
  return {
    file, view, pane,
    pages: pdf?.container?.querySelectorAll?.('.pdfpage[src]').length ?? 0,
    pages_total: pdf?.numPages ?? artifact?.numPages ?? 0,
    elements: doc?.getElementsByTagName?.('*').length ?? 0,
    svgs: doc?.querySelectorAll?.('svg').length ?? 0,
    units: doc?.querySelectorAll?.('.tp-unit').length ?? 0,
    ...(Number.isFinite(heap) ? { heap_mb: Math.round(heap / 1048576) } : {}),
  };
}

/** Heartbeat in localStorage while visible; report stale unclean prior exits once to /api/diag/exit. */
export function startExitReporter({
  kind = 'main', storage, document: doc, window: win, snapshot = () => ({}), report,
  setRepeat = (fn, ms) => setInterval(fn, ms), clearRepeat = (id) => clearInterval(id), now = () => Date.now(),
} = {}) {
  if (!storage || typeof report !== 'function') return () => {};
  const key = `ws:alive:${kind}`;
  const write = (rec) => { try { storage.setItem(key, JSON.stringify(rec)); } catch {} };
  let prev = null;
  try { prev = JSON.parse(storage.getItem(key) || 'null'); } catch {}
  if (prev && prev.clean === false && Number.isFinite(prev.last) && now() - prev.last > STALE_PEER_MS) {
    try { report({ ...prev, gap: Math.round((now() - prev.last) / 1000) }); } catch {}
  }
  let beats = 0;
  const rec = {
    kind, start: now(), clean: false, ua: String(win?.navigator?.userAgent ?? '').slice(0, 160),
    w: win?.innerWidth ?? 0, h: win?.innerHeight ?? 0, dpr: win?.devicePixelRatio || 1,
  };
  const beat = (fromTimer) => {
    if (fromTimer && doc?.visibilityState === 'hidden') return;
    Object.assign(rec, snapshot() ?? {}, { last: now(), beats: ++beats, vis: doc?.visibilityState ?? 'visible' });
    write(rec);
  };
  beat(false);
  const timer = setRepeat(() => beat(true), HEARTBEAT_MS);
  const onVis = () => beat(false);
  const onHide = () => { beat(false); rec.clean = true; write(rec); };
  const onShow = (e) => { if (e?.persisted) { rec.clean = false; beat(false); } };
  doc?.addEventListener?.('visibilitychange', onVis);
  win?.addEventListener?.('pagehide', onHide);
  win?.addEventListener?.('pageshow', onShow);
  return () => {
    clearRepeat(timer);
    doc?.removeEventListener?.('visibilitychange', onVis);
    win?.removeEventListener?.('pagehide', onHide);
    win?.removeEventListener?.('pageshow', onShow);
  };
}

/** Fire-and-forget POST to /api/diag/exit with keepalive enabled. */
export function sendExitReport(fetchFn, body) {
  if (typeof fetchFn === 'function') {
    fetchFn('/api/diag/exit', {
      method: 'POST', credentials: 'include', keepalive: true,
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    }).catch(() => {});
  }
}

/** Keep --vtop / --vvh / --kb CSS variables aligned with visualViewport in detached windows. */
export function attachVisualViewportVars({ window: win, document: doc } = {}) {
  const vv = win?.visualViewport, st = doc?.documentElement?.style;
  if (!vv || !st?.setProperty) return () => {};
  const sync = () => {
    st.setProperty('--vtop', `${Math.max(0, Math.round(vv.offsetTop || 0))}px`);
    st.setProperty('--vvh', `${Math.max(0, Math.round(vv.height || 0))}px`);
    st.setProperty('--kb', `${Math.max(0, Math.round((win.innerHeight || 0) - (vv.height || 0) - (vv.offsetTop || 0)))}px`);
  };
  sync();
  vv.addEventListener?.('resize', sync); vv.addEventListener?.('scroll', sync);
  return () => { vv.removeEventListener?.('resize', sync); vv.removeEventListener?.('scroll', sync); };
}

/** Sync ws-narrow / ws-wide / ws-touch-ui classes for standalone detached surfaces. */
export function attachResponsiveClasses({ window: win, document: doc } = {}) {
  const narrow = win?.matchMedia?.(NARROW_MEDIA_QUERY) ?? null;
  const coarse = win?.matchMedia?.('(pointer: coarse)') ?? null;
  const sync = () => {
    const isNarrow = Boolean(narrow?.matches);
    const isTouchUi = isNarrow || Boolean(coarse?.matches);
    for (const el of [doc?.documentElement, doc?.body]) {
      el?.classList?.toggle?.('ws-narrow', isNarrow);
      el?.classList?.toggle?.('ws-wide', !isNarrow);
      el?.classList?.toggle?.('ws-touch-ui', isTouchUi);
    }
  };
  sync();
  narrow?.addEventListener?.('change', sync);
  coarse?.addEventListener?.('change', sync);
  return () => {
    narrow?.removeEventListener?.('change', sync);
    coarse?.removeEventListener?.('change', sync);
  };
}

/** Shared #authbar and #ws-toast controller across main and detached workspace shells. */
export function createShellBanners({ document: doc, scheduleTimer, cancelTimer = (id) => clearTimeout(id), isDisposed = () => false } = {}) {
  let authBar = null, toastTimer = null;
  return {
    showAuthExpired() {
      if (isDisposed() || authBar || !doc?.body || !doc.createElement) return;
      const bar = doc.createElement('div');
      bar.setAttribute('id', 'authbar'); bar.setAttribute('role', 'alert');
      const msg = doc.createElement('span'); msg.textContent = '登录已过期，后续请求均会失败：';
      const a = doc.createElement('a'); a.setAttribute('href', '/login'); a.textContent = '重新登录';
      bar.append(msg, a); doc.body.appendChild(bar); authBar = bar;
    },
    showToast(message) {
      const el = doc?.getElementById?.('ws-toast');
      if (!el || typeof message !== 'string' || !message) return;
      el.textContent = message; el.hidden = false;
      if (toastTimer !== null) cancelTimer(toastTimer);
      toastTimer = scheduleTimer(() => { toastTimer = null; el.hidden = true; }, 4000);
    },
    dispose() {
      if (toastTimer !== null) { cancelTimer(toastTimer); toastTimer = null; }
      authBar?.remove?.(); authBar = null;
    },
  };
}

/** Bounded deduper for cross-window explainer ask requests over BroadcastChannel. */
export function createExplainRequestDeduper(limit = 256) {
  const seen = new Set();
  return (m) => {
    if (!m || typeof m.request_id !== 'string' || !m.request_id || !Number.isFinite(m.expires_at) || m.expires_at <= Date.now() || seen.has(m.request_id)) return false;
    seen.add(m.request_id);
    if (seen.size > limit) { const old = seen.values().next().value; if (old !== undefined) seen.delete(old); }
    return true;
  };
}

/** Idempotent cleanup, listener, and timer tracker with phased disposal and cancellable intervals. */
export function createCleanupBag() {
  const cleanups = [], timers = new Set(), intervals = new Set();
  let disposed = false;
  return {
    get disposed() { return disposed; },
    add(fn) { if (typeof fn !== 'function') return; if (disposed) { try { fn(); } catch {} } else cleanups.push(fn); },
    listen(target, type, handler, options) {
      if (disposed || typeof target?.addEventListener !== 'function') return () => {};
      target.addEventListener(type, handler, options);
      let active = true;
      const off = () => { if (active) { active = false; target.removeEventListener(type, handler, options); } };
      cleanups.push(off);
      return off;
    },
    scheduleTimer(cb, ms) {
      if (disposed) return null;
      const id = setTimeout(() => { timers.delete(id); if (!disposed) cb(); }, ms);
      timers.add(id);
      return id;
    },
    cancelTimer(id) { clearTimeout(id); timers.delete(id); },
    trackedRepeat(fn, ms) {
      if (disposed) return null;
      const id = setInterval(() => { if (!disposed) fn(); }, ms);
      id?.unref?.(); intervals.add(id);
      return id;
    },
    cancelRepeat(id) { clearInterval(id); intervals.delete(id); },
    dispose(onAfter) {
      if (disposed) return;
      disposed = true;
      for (const id of timers) clearTimeout(id); timers.clear();
      for (const id of intervals) clearInterval(id); intervals.clear();
      for (const fn of cleanups.splice(0)) { try { fn(); } catch {} }
      try { onAfter?.(); } catch {}
    },
  };
}

/** Install common surface chrome: bar wheel, tooltips, stale-asset watcher, and exit heartbeat. */
export function startSurfaceLifecycle({ bag, document: doc, window: win, api, barSelector, exitKind, isBusy = () => true, exitSnapshot = () => ({}) } = {}) {
  if (!bag || bag.disposed || !doc?.createElement || !win?.location?.protocol?.startsWith?.('http')) return null;
  if (barSelector) bag.add(attachHorizontalBarWheel(doc, barSelector));
  bag.add(attachEdgeSwipeGuard({ window: win }));
  bag.add(attachQuickTooltips({ document: doc, window: win }));
  const reload = () => win.location.reload();
  const updates = createUpdateChecker({
    api, document: doc, bootVersion: typeof win.__ASSET_V === 'string' ? win.__ASSET_V : null, isBusy,
    onStale: () => showUpdateBar({ document: doc, reload }),
    reload, setRepeat: bag.trackedRepeat, clearRepeat: bag.cancelRepeat,
  });
  bag.add(updates.stop);
  void updates.start();
  bag.listen(doc, 'visibilitychange', updates.check);
  bag.listen(win, 'focus', updates.onFocus);
  const fetchFn = typeof win.fetch === 'function' ? win.fetch.bind(win) : null;
  bag.add(startExitReporter({
    kind: exitKind, storage: win.localStorage, document: doc, window: win, snapshot: exitSnapshot,
    report: (body) => sendExitReport(fetchFn, body), setRepeat: bag.trackedRepeat, clearRepeat: bag.cancelRepeat,
  }));
}

/** Boot an entry shell once when #workspace-root is present and not yet marked wsBooted. */
export function autoBootSurface(bootFn, doc = globalThis.document) {
  const root = doc?.getElementById?.('workspace-root');
  if (root && root.dataset?.wsBooted !== '1') { if (root.dataset) root.dataset.wsBooted = '1'; void bootFn(); }
}
