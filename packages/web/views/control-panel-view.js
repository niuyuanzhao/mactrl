// Control panel (opt-in bundle): the real service web UIs in lazily created iframes, the code-server
// overlay with exclusive takeover, and the self-drawn pages (UCP models, UCP perf, runtime
// policies, hosts/VPN/Colab, Claude settings + MCP, personal memory, app directory) over the control-panel routes.
// Mounting builds DOM only and injects /static/control-panel/control-panel.css once; nothing is
// fetched and no timer runs until activate(). deactivate() stops every page's polling and unloads
// the embedded UI, matching the legacy panel close.
import { createPanelKit } from '../control-panel/panel.js';
import { SERVICE_TABS, createServiceFrames } from '../control-panel/services.js';
import { createWebBridgeStatus } from '../control-panel/web-bridge.js';
import { createCodeLayer } from '../control-panel/code-layer.js';
import { resolveStaticAssetUrl } from '../shared/render.js';

const STYLESHEET_HREF = '/static/control-panel/control-panel.css';
const NOTICE_MS = 4000;

export const CONTROL_PANEL_STRINGS = Object.freeze({
  tabsLabel: '服务面板页面',
  code: '代码',
  codeTitle: '代码（VS Code）',
  models: '模型',
  perf: 'UCP 性能',
  policy: '策略',
  hosts: '主机',
  claude: 'Claude',
  memory: '记忆',
  apps: '应用',
  reload: '重新载入当前页',
  reloadAutoRefresh: '重新载入当前页（Bifrost 仪表盘选择 1 小时时间窗时，每 30 秒自动刷新）',
  reloadRefreshBroken: '重新载入当前页 · Bifrost 仪表盘自动刷新未生效：未找到可用的数据仓库，可能与 Bifrost 升级后的结构变更有关。',
  pop: '在独立窗口中打开',
  windowTitle: '服务 · ',
  close: '关闭',
});

// Self-drawn pages in tab order after the embedded service tabs; loaded dynamically on first visit.
const PAGE_TABS = Object.freeze([
  Object.freeze({ id: 'models', load: () => import('../control-panel/models.js').then((m) => m.createModelsPage) }),
  Object.freeze({ id: 'perf', load: () => import('../control-panel/perf.js').then((m) => m.createPerfPage) }),
  Object.freeze({ id: 'policy', load: () => import('../control-panel/policies.js').then((m) => m.createPoliciesPage) }),
  Object.freeze({ id: 'hosts', load: () => import('../control-panel/hosts.js').then((m) => m.createHostsPage) }),
  Object.freeze({ id: 'claude', load: () => import('../control-panel/claude-settings.js').then((m) => m.createClaudePage) }),
  Object.freeze({ id: 'memory', load: () => import('../control-panel/memory.js').then((m) => m.createMemoryPage) }),
  Object.freeze({ id: 'apps', load: () => import('../control-panel/apps.js').then((m) => m.createAppsPage) }),
]);
const PAGE_SPECS = new Map(PAGE_TABS.map((spec) => [spec.id, spec]));

/**
 * Mount the control panel into `container`. Returns {activate, deactivate, dispose}: activate()
 * when the panel becomes visible (hydrates the current tab and starts its polling), deactivate()
 * when it is hidden (stops polling, unloads the embedded UI). `renderer` is accepted for the
 * optional-view contract; these pages render plain DOM text only. With `onClose` (the host's
 * "hide this panel" action) the panel is the legacy full-screen overlay with its own close
 * buttons and Escape; without it the panel fills its container. The optional underlying-view
 * callbacks run synchronously as the touch code layer covers or reveals the workspace.
 */
export function mountControlPanel({
  container,
  api,
  document: doc = container?.ownerDocument ?? globalThis.document ?? null,
  window: win = doc?.defaultView ?? globalThis.window ?? null,
  renderer = null,
  setTimer,
  clearTimer,
  setRepeat,
  clearRepeat,
  onClose = null,
  onPop = null,
  onCodePop = null,
  onCodeOpen = null,
  onCodeClose = null,
  onSuspendUnderlying = null,
  onResumeUnderlying = null,
  standalone = false,
  codeStandalone = false,
  pageLoaders = null,
} = {}) {
  if (!container || !doc || typeof doc.createElement !== 'function') {
    throw new TypeError('Expected a DOM container and document.');
  }
  void renderer;
  if (doc.head && !doc.querySelector?.('link[data-control-panel-css]')) {
    const link = doc.createElement('link');
    link.setAttribute('rel', 'stylesheet');
    link.setAttribute('href', resolveStaticAssetUrl(STYLESHEET_HREF, win));
    link.setAttribute('data-control-panel-css', '');
    doc.head.appendChild(link);
  }

  let noticeTimer = null;
  const kit = createPanelKit({
    document: doc, window: win, api, setTimer, clearTimer, setRepeat, clearRepeat,
    notify: (message) => showNotice(message),
  });
  const { el, button } = kit;
  const S = CONTROL_PANEL_STRINGS;

  const closable = typeof onClose === 'function';
  const root = el('div', closable ? 'cp-root cp-overlay' : 'cp-root');
  const bar = el('header', 'ph cp-tabs');
  const tabStrip = el('div', 'cp-tabstrip');
  tabStrip.setAttribute('role', 'tablist');
  tabStrip.setAttribute('aria-label', S.tabsLabel);
  const notice = el('div', 'cp-notice');
  notice.setAttribute('role', 'status');
  notice.hidden = true;
  const body = el('div', 'cp-body');
  const serviceHost = el('div', 'cp-service');
  body.appendChild(serviceHost);
  root.append(bar, notice, body);
  container.appendChild(root);

  const frames = createServiceFrames(kit, { host: serviceHost, onRefreshState: () => paintReload() });
  const bridge = createWebBridgeStatus(kit, {
    onHelperView(helper) {
      if (active && view === 'gw') frames.show(helper ? 'gwlogin' : 'gw');
    },
  });
  serviceHost.appendChild(bridge.root);
  const code = createCodeLayer(kit, {
    host: root,
    onSuspendUnderlying,
    onResumeUnderlying,
    onPopOut: onCodePop,
    onOpen: onCodeOpen,
    onClose: onCodeClose,
    standalone: codeStandalone,
  });
  const pages = new Map();
  const pageLoads = new Map();

  function loadFactory(id) {
    if (pageLoads.has(id)) return pageLoads.get(id);
    const loader = pageLoaders?.[id] ?? PAGE_SPECS.get(id).load;
    const pending = Promise.resolve().then(loader).finally(() => pageLoads.delete(id));
    pageLoads.set(id, pending);
    return pending;
  }

  const tabButtons = new Map();
  function addTab(id, label, title, onClick) {
    const b = button(label, '', title, onClick);
    b.dataset.v = id;
    b.setAttribute('role', 'tab');
    tabStrip.appendChild(b);
    tabButtons.set(id, b);
    return b;
  }
  // Close buttons on both ends and reload stay pinned while the middle tab strip scrolls.
  const closeButton = () => {
    const b = button('✕', 'svcx', S.close, () => onClose());
    b.setAttribute('aria-label', S.close);
    return b;
  };
  if (closable) bar.appendChild(closeButton());
  for (const t of SERVICE_TABS) addTab(t.id, t.label, '', () => show(t.id));
  for (const spec of PAGE_TABS) addTab(spec.id, S[spec.id], '', () => show(spec.id));
  bar.appendChild(tabStrip);
  if (!standalone && typeof onPop === 'function') {
    const pop = button('⧉', 'cp-pop', S.pop, () => { if (active) onPop(view); });
    pop.setAttribute('id', 'svcpop');
    pop.setAttribute('aria-label', S.pop);
    bar.appendChild(pop);
  }
  const reloadBtn = button('↺', 'cp-reload', S.reload, () => reloadCurrent());
  reloadBtn.setAttribute('aria-label', S.reload);
  bar.appendChild(reloadBtn);

  // The reload button carries the embedded page's auto-refresh status: a broken hook is visible.
  function paintReload() {
    const state = frames.refreshState(view);
    const title = state === 'ready' ? S.reloadAutoRefresh : state === 'unsupported' ? S.reloadRefreshBroken : S.reload;
    reloadBtn.title = title;
    reloadBtn.setAttribute('aria-label', title);
    reloadBtn.classList.toggle('warn', state === 'unsupported');
  }
  if (closable) bar.appendChild(closeButton());

  let view = SERVICE_TABS[0].id;
  let slot = null;
  let active = false;
  let disposed = false;

  function showNotice(message) {
    if (disposed) return;
    notice.textContent = String(message ?? '');
    notice.hidden = !notice.textContent;
    kit.cancel(noticeTimer);
    noticeTimer = kit.later(() => {
      notice.hidden = true;
      noticeTimer = null;
    }, NOTICE_MS);
  }

  function closeSlot() {
    kit.cancelObservation('cp:page-load');
    if (!slot) return;
    slot.root.hidden = true;
    slot.close();
    slot = null;
  }

  function show(id) {
    if (!tabButtons.has(id) || disposed) return;
    if (!active) { view = id; return; }
    if (id === view && slot) return;
    closeSlot();
    view = id;
    if (standalone) doc.title = S.windowTitle + tabButtons.get(id).textContent;
    for (const [tabId, b] of tabButtons) { b.classList.toggle('on', tabId === id); b.setAttribute('aria-selected', String(tabId === id)); }
    tabButtons.get(id)?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
    if (PAGE_SPECS.has(id)) {
      frames.hide();
      paintReload();
      const loaded = pages.get(id);
      if (loaded) { slot = loaded; slot.root.hidden = false; slot.open(); return; }
      void kit.observe('cp:page-load', () => loadFactory(id), (factory) => {
        if (typeof factory !== 'function' || !active || view !== id) return;
        const page = factory(kit);
        body.appendChild(page.root);
        pages.set(id, page);
        slot = page;
        page.root.hidden = false;
        page.open();
      }, { onError: (err) => { if (active && view === id) showNotice(String(err?.message ?? err)); } });
      return;
    }
    if (id === 'gw') { slot = bridge; bridge.open(); }
    else frames.show(id);
    paintReload();
  }

  function reloadCurrent() {
    if (!active) return;
    const page = pages.get(view);
    if (page) page.refresh();
    else if (PAGE_SPECS.has(view)) show(view);
    else {
      frames.reload();
      if (view === 'gw') void bridge.refresh();
    }
  }

  function onVisibility() {
    if (!active) return;
    const visible = !kit.pageHidden();
    slot?.onVisibility?.(visible);
  }

  // Escape closes the overlay; the code layer above it handles its own Escape first.
  function onKey(e) {
    if (e.key === 'Escape' && active && closable && !code.isOpen && !e.defaultPrevented) onClose();
  }

  function activate() {
    if (disposed || active) return;
    active = true;
    doc.addEventListener?.('visibilitychange', onVisibility);
    doc.addEventListener?.('keydown', onKey);
    show(view);
  }

  function deactivate() {
    if (disposed || !active) return;
    active = false;
    closeSlot();
    doc.removeEventListener?.('visibilitychange', onVisibility);
    doc.removeEventListener?.('keydown', onKey);
    frames.hide();
    code.close();
  }

  function dispose() {
    if (disposed) return;
    deactivate();
    disposed = true;
    for (const page of pages.values()) page.dispose();
    pages.clear();
    pageLoads.clear();
    bridge.dispose();
    frames.dispose();
    code.dispose();
    kit.dispose();
    root.remove?.();
  }

  return {
    root,
    activate,
    deactivate,
    dispose,
    show,
    get view() { return view; },
    get active() { return active; },
    get disposed() { return disposed; },
    get pages() { return new Map(pages); },
    get frames() { return frames; },
    get code() { return code; },
  };
}
