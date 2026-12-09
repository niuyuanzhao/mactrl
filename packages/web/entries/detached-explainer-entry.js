// Lightweight detached entry for /?win=explain: mounts only the explainer panel and document
// renderers (markdown-it, katex, mathsplit, katex.min.css) without importing terminal, files,
// preview, translate, control-panel, or voice modules, and without opening /api/read/watch or
// loading xterm.js.
import { createApiClient } from '../shared/api.js';
import { createMarkdownDom } from '../shared/md-dom.js';
import { attachHorizontalBarWheel, attachQuickTooltips } from '../shared/pointer-ui.js';
import { createSvgIcon, loadClassicScript, resolveStaticAssetUrl } from '../shared/render.js';
import {
  attachVisualViewportVars, createCleanupBag, createExplainRequestDeduper, createShellBanners, createUpdateChecker,
  sendExitReport, showUpdateBar, startExitReporter,
} from './app-lifecycle.js';
import { mountExplainer } from '../views/explainer-view.js';

const DOC_VENDOR_STYLES = Object.freeze([
  '/static/vendor/dist/katex.min.css',
]);

const DOC_VENDOR_SCRIPTS = Object.freeze([
  ['/static/vendor/dist/markdown-it.min.js', 'markdownit'],
  ['/static/vendor/dist/katex.min.js', 'katex'],
  ['/static/vendor/dist/mathsplit.min.js', 'MathSplit'],
]);

const EX_DOCK_PATHS = Object.freeze(['M9.5 2H3.5A1.5 1.5 0 0 0 2 3.5v9A1.5 1.5 0 0 0 3.5 14H12a1.5 1.5 0 0 0 1.5-1.5V8M14 2L7.5 8.5M7.5 4.5v4h4']);

function hasExplainerBundle(capabilities) {
  if (!capabilities || typeof capabilities !== 'object') return false;
  if (Array.isArray(capabilities.bundles)) {
    for (const entry of capabilities.bundles) {
      if (typeof entry === 'string' && entry.trim().toLowerCase() === 'explainer') return true;
    }
  }
  if (capabilities.modules && typeof capabilities.modules === 'object' && !Array.isArray(capabilities.modules)) {
    if (capabilities.modules.explainer === true) return true;
  }
  return false;
}

function defaultWsUrl(win, path) {
  const loc = win?.location;
  if (!loc?.host) return path;
  const proto = loc.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${proto}//${loc.host}${path}`;
}

function injectDocStylesheets(doc, win) {
  if (!doc?.head || typeof doc.createElement !== 'function' || typeof doc.head.appendChild !== 'function') return;
  for (const rawHref of DOC_VENDOR_STYLES) {
    const existing = typeof doc.querySelector === 'function'
      ? doc.querySelector(`link[rel="stylesheet"][href="${rawHref}"], link[rel="stylesheet"][href^="${rawHref}?"]`)
      : null;
    if (existing) continue;
    try {
      const link = doc.createElement('link');
      const resolved = resolveStaticAssetUrl(rawHref, win);
      link.rel = 'stylesheet';
      link.href = resolved;
      link.setAttribute?.('rel', 'stylesheet');
      link.setAttribute?.('href', resolved);
      link.onerror = () => {};
      doc.head.appendChild(link);
    } catch {}
  }
}

async function loadDocumentRenderers(win, doc) {
  const isHttpBrowser = Boolean(
    doc?.head
    && typeof doc.createElement === 'function'
    && typeof win?.location?.protocol === 'string'
    && win.location.protocol.startsWith('http'),
  );
  if (!isHttpBrowser) return;
  injectDocStylesheets(doc, win);
  await Promise.allSettled(
    DOC_VENDOR_SCRIPTS.map(([url, globalName]) => loadClassicScript(resolveStaticAssetUrl(url, win), { document: doc, globalName })),
  );
}

export async function createDetachedExplainerShell({
  document: doc = globalThis.document ?? null,
  window: win = globalThis.window ?? null,
  api = createApiClient({ fetchImpl: win?.fetch?.bind(win) }),
  capabilities = null,
  watchFactory = (url) => new EventSource(url),
  explainerSocketFactory = typeof win?.WebSocket === 'function' ? (url) => new win.WebSocket(url) : null,
  loadRenderers = true,
} = {}) {
  const bag = createCleanupBag();
  const { listen, trackedRepeat } = bag;
  const freshBusExplainRequest = createExplainRequestDeduper();
  let explainer = null;
  let explainerActivated = false;
  let panelBus = null;
  let retired = false;
  let retiring = false;
  let localClaim = '';
  let claimAt = 0;

  function query(id) {
    return doc && typeof doc.getElementById === 'function' ? doc.getElementById(id) : null;
  }

  function setClass(el, name, enabled) {
    el?.classList?.toggle?.(name, Boolean(enabled));
  }

  const banners = createShellBanners({
    document: doc,
    scheduleTimer: bag.scheduleTimer,
    cancelTimer: bag.cancelTimer,
    isDisposed: () => bag.disposed,
  });
  const { showAuthExpired, showToast } = banners;

  function sendWindowState(type, extra = {}) {
    panelBus?.postMessage({
      type,
      kind: 'explain',
      claim: localClaim,
      at: claimAt,
      ...extra,
    });
  }

  function syncVisible() {
    const exPanel = query('explainer-panel');
    const visible = !retired && Boolean(explainer);
    if (exPanel) exPanel.hidden = !visible;
    if (visible && explainer) {
      if (!explainerActivated) {
        explainerActivated = true;
        void explainer.activate?.();
      } else {
        explainer.controller?.resume?.();
        explainer.afterShow?.();
      }
    }
  }

  function claimWindow() {
    if (retiring || bag.disposed) return;
    localClaim = win?.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random()}`;
    claimAt = Date.now();
    retired = false;
    query('window-retired')?.setAttribute('hidden', '');
    setClass(doc?.body, 'window-retired', false);
    syncVisible();
    sendWindowState('claim');
  }

  async function retireWindow() {
    if (retired || retiring || bag.disposed) return;
    retiring = true;
    explainer?.beforeHide?.();
    explainer?.controller?.suspend?.();
    const exPanel = query('explainer-panel');
    if (exPanel) exPanel.hidden = true;
    retiring = false;
    retired = true;
    sendWindowState('gone');
    try { win?.close?.(); } catch { /* Desktop webviews may not support close. */ }
    setClass(doc?.body, 'window-retired', true);
    query('window-retired')?.removeAttribute('hidden');
  }

  function openDetachedBus() {
    if (panelBus || typeof win?.BroadcastChannel !== 'function') return;
    panelBus = new win.BroadcastChannel('ws:detached-panels');
    bag.add(() => panelBus.close());
    listen(panelBus, 'message', ({ data: m }) => {
      if (m?.type === 'who') {
        if (!retired && !retiring) sendWindowState('here');
        return;
      }
      if (m?.kind !== 'explain' || typeof m.claim !== 'string' || !m.claim || retired || retiring) return;
      if (m.type === 'pull' && m.claim === localClaim) void retireWindow();
      if (m.type === 'explain-ask' && m.claim === localClaim && freshBusExplainRequest(m)) {
        const accepted = explainer?.sendContext?.(m.ctx, { surface: m.ctx?.preview_ref ? 'preview' : 'box' }) === true;
        panelBus?.postMessage({ type: 'explain-ack', kind: 'explain', claim: localClaim, request_id: m.request_id, accepted });
        return;
      }
      if ((m.type === 'claim' || m.type === 'here') && Number.isFinite(m.at)
        && (m.at > claimAt || (m.at === claimAt && m.claim > localClaim))) {
        void retireWindow();
      }
    });
  }

  function dispose() {
    bag.dispose(() => {
      banners.dispose();
      explainer?.dispose?.();
      explainer = null;
    });
  }

  try {
    bag.add(api.subscribeAuthRequired?.(showAuthExpired));

    openDetachedBus();

    setClass(doc?.body, 'win', true);
    setClass(doc?.body, 'win-explain', true);
    setClass(doc?.body, 'ws-explainer-window', true);
    setClass(doc?.body, 'ex-off', false);
    bag.add(attachVisualViewportVars({ document: doc, window: win }));

    let resolvedCapabilities = capabilities ?? (win?.__CAPABILITIES__ && typeof win.__CAPABILITIES__ === 'object' ? win.__CAPABILITIES__ : null);
    if (!resolvedCapabilities) {
      const capRes = await api.getJson('/api/capabilities', { cache: 'no-store' });
      resolvedCapabilities = capRes.ok && capRes.data && typeof capRes.data === 'object' ? capRes.data : { bundles: [] };
    }
    if (bag.disposed) return { get disposed() { return bag.disposed; }, explainer: null, dispose };

    if (loadRenderers && doc && typeof doc.createElement === 'function') {
      await loadDocumentRenderers(win, doc);
    }
    if (bag.disposed) return { get disposed() { return bag.disposed; }, explainer: null, dispose };

    const mountEl = query('explainer-mount') ?? query('explainer-panel');
    if (hasExplainerBundle(resolvedCapabilities) && doc && typeof doc.createElement === 'function' && mountEl && typeof mountEl.appendChild === 'function') {
      const markdownIt = win?.markdownit ?? globalThis.markdownit ?? null;
      const markdownDom = typeof markdownIt === 'function'
        ? createMarkdownDom({ markdownIt, katex: win?.katex ?? globalThis.katex ?? null, document: doc })
        : null;
      explainer = mountExplainer({
        container: mountEl,
        api,
        watchFactory,
        socketFactory: explainerSocketFactory ? (path) => explainerSocketFactory(defaultWsUrl(win, path)) : null,
        onAuthExpired: showAuthExpired,
        markdownDom,
        document: doc,
        window: win,
        onRequestVisible: () => {},
      });
      const exHeader = explainer?.view?.elements?.header;
      if (exHeader && typeof exHeader.appendChild === 'function' && !query('exdock')) {
        const dockBtn = doc.createElement('button');
        dockBtn.setAttribute('type', 'button');
        dockBtn.setAttribute('id', 'exdock');
        dockBtn.className = 'ws-btn ctl-sm ws-icon-btn';
        dockBtn.setAttribute('title', '移回主窗口');
        dockBtn.setAttribute('aria-label', '移回主窗口');
        dockBtn.hidden = false;
        dockBtn.appendChild(createSvgIcon(doc, EX_DOCK_PATHS));
        listen(dockBtn, 'click', () => { void retireWindow(); });
        exHeader.appendChild(dockBtn);
      }
    }

    claimWindow();
    listen(win, 'pagehide', () => { if (!retired) sendWindowState('gone'); });
    listen(win, 'pageshow', (event) => { if (event?.persisted && !retired) claimWindow(); });
    listen(query('window-continue'), 'click', claimWindow);
    if (query('exdock')) query('exdock').hidden = false;

    if (!bag.disposed && doc && typeof doc.createElement === 'function' && win?.location?.protocol?.startsWith?.('http')) {
      bag.add(attachHorizontalBarWheel(doc, '.ex-bar'));
      bag.add(attachQuickTooltips({ document: doc, window: win }));
      const updates = createUpdateChecker({
        api,
        document: doc,
        bootVersion: typeof win.__ASSET_V === 'string' ? win.__ASSET_V : null,
        isBusy: () => true,
        onStale: () => showUpdateBar({ document: doc, reload: () => win.location.reload() }),
        reload: () => win.location.reload(),
        setRepeat: trackedRepeat,
        clearRepeat: (id) => clearInterval(id),
      });
      void updates.start();
      listen(doc, 'visibilitychange', () => { void updates.check(); });
      listen(win, 'focus', () => { void updates.onFocus(); });
      const fetchFn = typeof win.fetch === 'function' ? win.fetch.bind(win) : null;
      bag.add(startExitReporter({
        kind: 'explain',
        storage: win.localStorage,
        document: doc,
        window: win,
        snapshot: () => ({ view: 'explain', pane: 'explain' }),
        report: (body) => sendExitReport(fetchFn, body),
        setRepeat: trackedRepeat,
        clearRepeat: (id) => clearInterval(id),
      }));
    }
  } catch (err) {
    dispose();
    throw err;
  }

  return {
    get disposed() { return bag.disposed; },
    get retired() { return retired; },
    get explainer() { return explainer; },
    api,
    showToast,
    retireWindow,
    claimWindow,
    dispose,
  };
}

const autoBootRoot = typeof globalThis.document !== 'undefined'
  && typeof globalThis.document?.getElementById === 'function'
  ? globalThis.document.getElementById('workspace-root')
  : null;
if (autoBootRoot && autoBootRoot.dataset?.wsBooted !== '1') {
  if (autoBootRoot.dataset) autoBootRoot.dataset.wsBooted = '1';
  void createDetachedExplainerShell();
}
