// Lightweight detached entry for /?win=explain: mounts only the explainer panel and document
// renderers (markdown-it, katex, mathsplit, katex.min.css) without importing terminal, files,
// preview, translate, control-panel, or voice modules, and without opening /api/read/watch or
// loading xterm.js.
import { createApiClient } from '../shared/api.js';
import { createPasteArbiter } from '../shared/clipboard.js';
import { createMarkdownDom } from '../shared/md-dom.js';
import { loadClassicScript, resolveStaticAssetUrl } from '../shared/render.js';
import {
  EX_DOCK_PATHS, attachResponsiveClasses, attachVisualViewportVars, autoBootSurface, bindCommandButtons, createCleanupBag,
  createExplainRequestDeduper, createShellBanners, hasCapabilityBundle,
  loadVendorAssets, resolveSurfaceCapabilities, resolveWsUrl, startSurfaceLifecycle,
} from './app-lifecycle.js';
import { mountExplainer } from '../views/explainer-view.js';
import { createDetachedLease } from '../shared/window-lease.js';

/** Boot the standalone /?win=explain surface with its detached lease and document renderers. */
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
  const { listen } = bag;
  const freshBusExplainRequest = createExplainRequestDeduper();
  let explainer = null;

  const query = (id) => (doc && typeof doc.getElementById === 'function' ? doc.getElementById(id) : null);
  const setClass = (el, name, enabled) => el?.classList?.toggle?.(name, Boolean(enabled));

  const banners = createShellBanners({
    document: doc,
    scheduleTimer: bag.scheduleTimer,
    cancelTimer: bag.cancelTimer,
    isDisposed: () => bag.disposed,
  });
  const { showAuthExpired, showToast } = banners;

  function syncVisible({ suspend = false } = {}) {
    const exPanel = query('explainer-panel');
    const shown = !suspend && !lease.retired && Boolean(explainer);
    if (!shown) explainer?.setVisible?.(false, { suspend });
    if (exPanel) exPanel.hidden = !shown;
    if (shown) void explainer.setVisible(true);
  }

  const lease = createDetachedLease({
    window: win,
    document: doc,
    kind: 'explain',
    listen,
    isDisposed: () => bag.disposed,
    onOwned: syncVisible,
    onRetire: () => syncVisible({ suspend: true }),
    onAsk: (m, reply) => {
      if (!freshBusExplainRequest(m)) return;
      const accepted = explainer?.sendContext?.(m.ctx, { surface: m.ctx?.preview_ref ? 'preview' : 'box' }) === true;
      reply({ type: 'explain-ack', request_id: m.request_id, accepted });
    },
  });
  const retireWindow = () => lease.retire();
  const claimWindow = () => lease.claim();

  function dispose() {
    bag.dispose(() => {
      banners.dispose();
      explainer?.dispose?.();
      explainer = null;
    });
  }

  try {
    bag.add(api.subscribeAuthRequired?.(showAuthExpired));

    // Claim before awaiting capabilities/vendors so reloads never dock the panel back to the opener.
    bag.add(lease.start());

    for (const [cls, on] of [['win', true], ['win-explain', true], ['ws-explainer-window', true], ['ex-off', false]]) {
      setClass(doc?.body, cls, on);
    }
    bag.add(attachResponsiveClasses({ document: doc, window: win }));
    bag.add(attachVisualViewportVars({ document: doc, window: win }));

    const resolvedCapabilities = await resolveSurfaceCapabilities({ capabilities, window: win, api });
    if (bag.disposed) return { get disposed() { return bag.disposed; }, explainer: null, dispose };

    const mountEl = query('explainer-mount') ?? query('explainer-panel');
    if (hasCapabilityBundle(resolvedCapabilities, 'explainer')
        && typeof doc?.createElement === 'function' && typeof mountEl?.appendChild === 'function') {
      if (loadRenderers) {
        await loadVendorAssets('explainer', {
          document: doc, window: win, loadScript: loadClassicScript, resolveUrl: resolveStaticAssetUrl,
        });
        if (bag.disposed) return { get disposed() { return bag.disposed; }, explainer: null, dispose };
      }
      const markdownIt = win?.markdownit ?? globalThis.markdownit ?? null;
      const markdownDom = typeof markdownIt === 'function'
        ? createMarkdownDom({ markdownIt, katex: win?.katex ?? globalThis.katex ?? null, document: doc })
        : null;
      const pasteArbiter = createPasteArbiter({
        document: doc,
        getSurfaces: () => [{
          name: 'explainer',
          root: mountEl,
          isVisible: () => !lease.retired && !query('explainer-panel')?.hidden,
        }],
      });
      pasteArbiter.noteSurface('explainer');
      bag.add(() => pasteArbiter.dispose());
      explainer = mountExplainer({
        container: mountEl,
        api,
        watchFactory,
        socketFactory: explainerSocketFactory ? (path) => explainerSocketFactory(resolveWsUrl(win, path)) : null,
        onAuthExpired: showAuthExpired,
        markdownDom,
        document: doc,
        window: win,
        resolvePasteOwner: pasteArbiter.resolveOwner,
      });
      bindCommandButtons(explainer?.view?.elements?.header, doc, listen, [{
        id: 'exdock',
        title: '移回主窗口',
        ariaLabel: '移回主窗口',
        hidden: false,
        icon: { paths: EX_DOCK_PATHS },
        onClick: () => { void retireWindow(); },
      }]);
    }

    syncVisible();
    if (query('exdock')) query('exdock').hidden = false;

    startSurfaceLifecycle({
      bag,
      document: doc,
      window: win,
      api,
      barSelector: '.ex-bar',
      exitKind: 'explain',
      isBusy: () => true,
      exitSnapshot: () => ({ view: 'explain', pane: 'explain' }),
    });
  } catch (err) {
    dispose();
    throw err;
  }

  return {
    get disposed() { return bag.disposed; },
    get retired() { return lease.retired; },
    get explainer() { return explainer; },
    api,
    showToast,
    retireWindow,
    claimWindow,
    dispose,
  };
}

autoBootSurface(() => createDetachedExplainerShell());
