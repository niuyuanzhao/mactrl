// Lightweight detached entry for /?win=svc and /?win=code: mounts only the control panel and
// code-server layer without importing terminal, files, preview, translate, explainer, or voice
// bundles, and without opening /api/read/watch or loading xterm.js.
import { createApiClient } from '../shared/api.js';
import {
  attachResponsiveClasses, attachVisualViewportVars, autoBootSurface, bindDetachedCodeHost, createCleanupBag, createShellBanners,
  hasCapabilityBundle, resolveSurfaceCapabilities, startSurfaceLifecycle,
} from './app-lifecycle.js';
import { mountControlPanel } from '../views/control-panel-view.js';
import { createDetachedLease } from '../shared/window-lease.js';

/** Boot the standalone /?win=svc or /?win=code surface with its detached lease. */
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
  const { listen } = bag;
  let panel = null;

  const query = (id) => (doc && typeof doc.getElementById === 'function' ? doc.getElementById(id) : null);
  const setClass = (el, name, enabled) => el?.classList?.toggle?.(name, Boolean(enabled));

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
    if (isCodeWindow) panel.code?.open?.();
    else panel.activate();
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

    // Claim before awaiting capabilities so reloads never dock the panel back to the opener.
    bag.add(lease.start());

    // Apply SSR/client body classes immediately so CSS shows only the panel surface.
    setClass(doc?.body, 'win', true);
    if (isServiceWindow) setClass(doc?.body, 'ws-service-window', true);
    if (isCodeWindow) {
      setClass(doc?.body, 'win-code', true);
      setClass(doc?.body, 'ws-code-window', true);
    }
    bag.add(attachResponsiveClasses({ document: doc, window: win }));
    bag.add(attachVisualViewportVars({ document: doc, window: win }));

    const resolvedCapabilities = await resolveSurfaceCapabilities({ capabilities, window: win, api });
    if (bag.disposed) return { get disposed() { return bag.disposed; }, panel: null, dispose };

    const paneEl = query('control-panel-pane');
    if (hasCapabilityBundle(resolvedCapabilities, 'control-panel')
        && doc && typeof doc.createElement === 'function' && paneEl && typeof paneEl.appendChild === 'function') {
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
      bindDetachedCodeHost({
        window: win,
        document: doc,
        listen,
        getCode: () => panel?.code,
        isRetired: () => lease.retired,
        onRetire: retireWindow,
      });
    }

    startSurfaceLifecycle({
      bag,
      document: doc,
      window: win,
      api,
      barSelector: '.cp-tabstrip, .cp-codebar',
      exitKind: windowKind,
      isBusy: () => true,
      exitSnapshot: () => ({ view: isCodeWindow ? 'code' : (panel?.view || 'svc'), pane: windowKind }),
    });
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

autoBootSurface(() => createDetachedPanelShell());
