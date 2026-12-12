// Lightweight detached entry for /?win=svc and /?win=code: mounts only the control panel and
// code-server layer without importing terminal, files, preview, translate, explainer, or voice
// bundles, and without opening /api/read/watch or loading xterm.js.
import { createApiClient } from '../shared/api.js';
import { attachHorizontalBarWheel, attachQuickTooltips } from '../shared/pointer-ui.js';
import {
  attachVisualViewportVars, createCleanupBag, createShellBanners, createUpdateChecker, sendExitReport, showUpdateBar,
  startExitReporter,
} from './app-lifecycle.js';
import { mountControlPanel } from '../views/control-panel-view.js';
import { createDetachedLease } from '../shared/window-lease.js';

function hasControlPanelBundle(capabilities) {
  if (!capabilities || typeof capabilities !== 'object') return false;
  if (Array.isArray(capabilities.bundles)) {
    for (const entry of capabilities.bundles) {
      if (typeof entry !== 'string') continue;
      const key = entry.trim().toLowerCase();
      if (key === 'control-panel' || key === 'control_panel' || key === 'admin') return true;
    }
  }
  if (capabilities.modules && typeof capabilities.modules === 'object' && !Array.isArray(capabilities.modules)) {
    if (capabilities.modules['control-panel'] === true
      || capabilities.modules.control_panel === true
      || capabilities.modules.admin === true) {
      return true;
    }
  }
  return false;
}

export async function createDetachedPanelShell({
  document: doc = globalThis.document ?? null,
  window: win = globalThis.window ?? null,
  api = createApiClient({ fetchImpl: win?.fetch?.bind(win) }),
  capabilities = null,
  pageLoaders = null,
} = {}) {
  const params = new URLSearchParams(win?.location?.search);
  const windowKind = params.get('win') === 'code' ? 'code' : 'svc';
  const isServiceWindow = windowKind === 'svc';
  const isCodeWindow = windowKind === 'code';
  const initialView = params.get('v') || params.get('view') || null;

  const bag = createCleanupBag();
  const { listen, trackedRepeat } = bag;
  let panel = null;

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

  function setHostVisible(visible) {
    const host = query('optional-panels');
    const pane = query('control-panel-pane');
    if (host) host.hidden = !visible;
    if (pane) pane.hidden = !visible;
  }

  // Show and start the mounted panel while this window owns it (a no-op before the panel mounts).
  function showOwned() {
    if (!panel || lease.retired) return;
    setHostVisible(true);
    if (isCodeWindow) {
      panel.code?.open?.();
    } else {
      panel.activate();
    }
  }

  const lease = createDetachedLease({
    window: win,
    document: doc,
    kind: windowKind,
    listen,
    isDisposed: () => bag.disposed,
    describe: () => ({ view: isServiceWindow ? panel?.view : undefined }),
    onOwned: () => showOwned(),
    onRetire: async () => {
      if (isCodeWindow && panel?.code) {
        await panel.code.handover?.();
        panel.code.close?.();
        panel.code.frame?.removeAttribute?.('src');
      }
      if (bag.disposed) return;
      if (isServiceWindow) {
        panel?.deactivate?.();
        setHostVisible(false);
      }
    },
  });
  const retireWindow = () => lease.retire();
  const claimWindow = () => lease.claim();

  function dispose() {
    bag.dispose(() => {
      banners.dispose();
      panel?.dispose?.();
      panel = null;
    });
  }

  try {
    bag.add(api.subscribeAuthRequired?.(showAuthExpired));

    // This window owns the panel from its first line: claiming before anything loads makes a reload
    // a handover the opener never sees.
    bag.add(lease.start());

    // Apply SSR/client body classes immediately so CSS shows only the panel surface.
    setClass(doc?.body, 'win', true);
    if (isServiceWindow) setClass(doc?.body, 'ws-service-window', true);
    if (isCodeWindow) {
      setClass(doc?.body, 'win-code', true);
      setClass(doc?.body, 'ws-code-window', true);
    }
    bag.add(attachVisualViewportVars({ document: doc, window: win }));

    let resolvedCapabilities = capabilities ?? (win?.__CAPABILITIES__ && typeof win.__CAPABILITIES__ === 'object' ? win.__CAPABILITIES__ : null);
    if (!resolvedCapabilities) {
      const capRes = await api.getJson('/api/capabilities', { cache: 'no-store' });
      resolvedCapabilities = capRes.ok && capRes.data && typeof capRes.data === 'object' ? capRes.data : { bundles: [] };
    }
    if (bag.disposed) return { get disposed() { return bag.disposed; }, panel: null, dispose };

    const paneEl = query('control-panel-pane');
    if (hasControlPanelBundle(resolvedCapabilities) && doc && typeof doc.createElement === 'function' && paneEl && typeof paneEl.appendChild === 'function') {
      panel = mountControlPanel({
        container: paneEl,
        api,
        document: doc,
        window: win,
        setTimer: (fn, ms) => setTimeout(fn, ms),
        clearTimer: (id) => clearTimeout(id),
        setRepeat: (fn, ms) => setInterval(fn, ms),
        clearRepeat: (id) => clearInterval(id),
        standalone: true,
        codeStandalone: isCodeWindow,
        pageLoaders,
        onClose: () => { void retireWindow(); },
      });
      if (isServiceWindow && initialView) panel.show(initialView);
    }
    showOwned();

    if (isCodeWindow) {
      const code = panel?.code;
      listen(win, 'message', (event) => {
        const frame = code?.frame;
        if (!frame?.src || event.source !== frame.contentWindow || event.origin !== new URL(frame.src).origin) return;
        if (event.data?.ws === 'code-ready') {
          frame.contentWindow.postMessage({ ws: 'code-host', win: true, bar: false }, event.origin);
        } else if (event.data === 'ws-code-close') {
          void retireWindow();
        }
      });
      listen(code?.root, 'click', (event) => {
        if (!event.target?.closest?.('.codex, .cp-codegone button:last-child')) return;
        event.stopPropagation();
        void retireWindow();
      }, true);
      listen(doc, 'keydown', (event) => {
        if (event.key !== 'Escape' || lease.retired) return;
        event.stopImmediatePropagation();
        void retireWindow();
      }, true);
    }

    if (!bag.disposed && doc && typeof doc.createElement === 'function' && win?.location?.protocol?.startsWith?.('http')) {
      bag.add(attachHorizontalBarWheel(doc, '.cp-tabstrip, .cp-codebar'));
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
        kind: windowKind,
        storage: win.localStorage,
        document: doc,
        window: win,
        snapshot: () => ({ view: isCodeWindow ? 'code' : (panel?.view || 'svc'), pane: windowKind }),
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
    get windowKind() { return windowKind; },
    get retired() { return lease.retired; },
    get panel() { return panel; },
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
  void createDetachedPanelShell();
}
